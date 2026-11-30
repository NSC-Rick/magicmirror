"""Runtime communication adapter.

Picks the right channel for a device:
- mode == 'live'      -> RuntimeClient (direct LAN HTTPS/HTTP today; a future
                         cloud tunnel adapter implements the same surface)
- mode == 'simulated' -> SimulatedRuntime (in-memory, no hardware)

Simulated runtimes are cached per-device so state persists between requests.
"""

from types import SimpleNamespace

from flask import current_app

from .device_client import RuntimeClient
from .simulator import SimulatedRuntime

_simulators = {}


def _snapshot(device):
    """Detach-free view of a Device row — ORM objects expire between
    requests, and simulators are cached for the session's lifetime."""
    return SimpleNamespace(
        id=device.id,
        name=device.name,
        active_character_id=device.active_character_id,
    )


def get_adapter(device):
    if device.mode == "live":
        timeout = current_app.config.get("DEVICE_TIMEOUT", 5)
        return RuntimeClient(device.base_url, device.api_token, timeout=timeout)
    if device.id not in _simulators:
        _simulators[device.id] = SimulatedRuntime(_snapshot(device))
    return _simulators[device.id]


def drop_simulator(device_id):
    _simulators.pop(device_id, None)


def default_device():
    """Return the first device marked usable, preferring live mirrors."""
    from ..models import Device

    live = Device.query.filter_by(mode="live").order_by(Device.name).first()
    if live:
        return live
    return Device.query.order_by(Device.name).first()
