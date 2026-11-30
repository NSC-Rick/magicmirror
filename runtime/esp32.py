"""ESP32 coprocessor integration boundary.

Recommended transport (see docs/esp32.md): MQTT over LAN — pub/sub matches
sensor telemetry (many→one) and lighting commands (one→many), brokers are
trivially hosted, and the Pi never needs to poll. Serial/UART is the
fallback for a wired-only build.

The coprocessor executes lighting effects LOCALLY — the Pi sends scene/
command intents, never per-frame LED data.

Transports implement Coprocessor.send(); only SimulatedEsp32 ships in v0.2.
"""

import logging
import threading
from abc import ABC, abstractmethod

from shared import constants as C

log = logging.getLogger("esp32")


class Coprocessor(ABC):
    @abstractmethod
    def send(self, command, zone=None, params=None, corr=None): ...
    @abstractmethod
    def status(self): ...
    @abstractmethod
    def simulate_event(self, name, params=None): ...


class SimulatedEsp32(Coprocessor):
    """In-memory coprocessor: tracks zone state, forwards injected sensor
    events to the runtime event handler. Enables full pre-hardware testing."""

    name = "simulated"

    def __init__(self, on_event=None, event_log=None):
        self._on_event = on_event
        self._log = event_log
        self._lock = threading.Lock()
        self._zones = {
            z: {"scene": "off", "brightness": 0, "color": "#000000",
                "effect": None}
            for z in C.ESP32_ZONES
        }
        self._events = []

    def send(self, command, zone=None, params=None, corr=None):
        params = params or {}
        if command not in C.ESP32_COMMANDS:
            raise ValueError(f"unknown esp32 command '{command}'")
        zones = [zone] if zone else C.ESP32_ZONES
        for z in zones:
            if z not in self._zones:
                raise ValueError(f"unknown zone '{z}'")
        with self._lock:
            for z in zones:
                st = self._zones[z]
                if command == "set_scene":
                    st["scene"] = params.get("scene", st["scene"])
                elif command == "set_brightness":
                    st["brightness"] = max(0, min(255, int(params.get("brightness", 0))))
                elif command == "set_color":
                    st["color"] = params.get("color", st["color"])
                elif command == "start_effect":
                    st["effect"] = params.get("effect", "pulse")
                elif command == "stop_effect":
                    st["effect"] = None
                elif command == "lighting_dormant":
                    st.update({"scene": "off", "brightness": 0, "effect": None})
        if self._log:
            self._log.log("esp32_command",
                          f"{command} -> {zones} {params}",
                          correlation_id=corr)
        return {"zones": zones, "command": command, "applied": True,
                "simulated": True}

    def simulate_event(self, name, params=None):
        if name not in C.ESP32_EVENTS:
            raise ValueError(f"unknown esp32 event '{name}'")
        entry = {"event": name, "params": params or {}, "simulated": True}
        with self._lock:
            self._events.append(entry)
            self._events = self._events[-200:]
        if self._log:
            self._log.log("esp32_event", f"esp32 event: {name}",
                          data=params or {})
        if self._on_event:
            self._on_event(name, params or {})
        return entry

    def status(self):
        with self._lock:
            return {"connected": True, "transport": self.name,
                    "zones": {k: dict(v) for k, v in self._zones.items()},
                    "recent_events": self._events[-10:],
                    "simulated": True}


def create_coprocessor(config, on_event=None, event_log=None):
    """Factory — transport selected via config.esp32.transport."""
    cfg = getattr(config, "esp32", {}) or {}
    transport = cfg.get("transport", "simulated")
    if transport == "simulated":
        return SimulatedEsp32(on_event=on_event, event_log=event_log)
    if transport == "none":
        return None
    log.warning("esp32 transport '%s' not implemented in v0.2; "
                "using simulator", transport)
    return SimulatedEsp32(on_event=on_event, event_log=event_log)
