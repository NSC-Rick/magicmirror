"""Runtime communication adapter.

Picks the right channel for a device:
- mode == 'live'      -> RuntimeClient (direct LAN HTTPS/HTTP today; a future
                         cloud tunnel adapter implements the same surface)
- mode == 'simulated' -> SimulatedRuntime (in-memory, no hardware)

Simulated runtimes are cached per-device so state persists between requests.
"""

from types import SimpleNamespace

from flask import current_app, request

from ..extensions import db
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
    """Return the default Runtime device for runtime operations.

    Restricted to ``device_type == "runtime"`` — an alphabetically first
    ESP32 controller must never win runtime traffic. Prefers live
    runtimes; falls back to simulated ones (blank/NULL device_type is
    treated as "runtime" for legacy rows)."""
    from ..models import Device

    runtime_type = db.func.coalesce(Device.device_type, "runtime")
    live = (Device.query.filter_by(mode="live")
            .filter(runtime_type == "runtime")
            .order_by(Device.name).first())
    if live:
        return live
    return (Device.query.filter(runtime_type == "runtime")
            .order_by(Device.name).first())


def selected_device(device_id=None):
    """The operator's chosen runtime device.

    Resolution order: explicit device_id → 'mm_device' browser cookie
    → default_device(). A cookie naming a deleted or non-runtime
    device is inert — it falls through to the default (the stale value
    is left in place; nothing writes cookies server-side).

    An UNREACHABLE device still resolves — adapters surface the
    connection failure per call; operational commands are never
    silently retargeted to a different device."""
    from ..models import Device

    did = device_id
    if not did:
        try:
            did = request.cookies.get("mm_device")
        except RuntimeError:           # outside a request context
            did = None
    if did:
        d = db.session.get(Device, did)
        if d and (d.device_type or "runtime") == "runtime":
            return d
    return default_device()


def resolve_runtime_device(device_id=None):
    """Pick a runtime-capable device.

    Returns ``(device, None)`` or ``(None, (code, message))``.
    An explicitly requested non-runtime device is rejected — runtime
    operations must never land on an ESP32 lighting controller."""
    from ..models import Device

    if device_id:
        d = db.session.get(Device, device_id)
        if not d:
            return None, ("not_found", "device not found")
        if (d.device_type or "runtime") != "runtime":
            return None, ("unsupported_device",
                          f"'{d.name}' is a {d.device_type} controller — "
                          f"select a runtime device for this operation")
        return d, None
    d = selected_device()
    if not d:
        return None, ("not_found", "no runtime device registered")
    return d, None
