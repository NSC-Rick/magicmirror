"""Shared diagnostic contract — System Health & Diagnostics Engine v1.

Both Runtime (collection/persistence) and Studio (visualization) share
these shapes. Rules honored throughout:

  * unimplemented/uncommissioned components are never reported healthy
  * every metric declares unit + supported flag + last-updated time
  * stale telemetry is explicitly marked, never silently aged
  * data_source is live | simulated | unavailable — always explicit
"""

DIAGNOSTIC_CONTRACT_VERSION = "1.0"

# -- health classifications ----------------------------------------------------
HEALTH_HEALTHY = "HEALTHY"
HEALTH_DEGRADED = "DEGRADED"
HEALTH_FAULTED = "FAULTED"
HEALTH_OFFLINE = "OFFLINE"
HEALTH_UNKNOWN = "UNKNOWN"
HEALTH_MAINTENANCE = "MAINTENANCE"

HEALTH_CLASSES = [
    HEALTH_HEALTHY, HEALTH_DEGRADED, HEALTH_FAULTED,
    HEALTH_OFFLINE, HEALTH_UNKNOWN, HEALTH_MAINTENANCE,
]

# ordering used for overall-rollup (worst wins)
HEALTH_SEVERITY_ORDER = [
    HEALTH_FAULTED, HEALTH_OFFLINE, HEALTH_DEGRADED,
    HEALTH_UNKNOWN, HEALTH_MAINTENANCE, HEALTH_HEALTHY,
]

# -- integration / commissioning status (tracked separately from health) -------
INTEGRATION_COMMISSIONED = "commissioned"
INTEGRATION_UNCOMMISSIONED = "uncommissioned"
INTEGRATION_INCOMPATIBLE = "incompatible"
INTEGRATION_NOT_CONFIGURED = "not_configured"
INTEGRATION_PENDING = "pending"          # placeholder integration
INTEGRATION_STATUSES = [
    INTEGRATION_COMMISSIONED, INTEGRATION_UNCOMMISSIONED,
    INTEGRATION_INCOMPATIBLE, INTEGRATION_NOT_CONFIGURED,
    INTEGRATION_PENDING,
]

# -- fault lifecycle ------------------------------------------------------------
FAULT_DETECTED = "detected"
FAULT_CONFIRMED = "confirmed"
FAULT_ACTIVE = "active"
FAULT_RECOVERED = "recovered"
FAULT_HISTORICAL = "historical"
FAULT_STATES = [FAULT_DETECTED, FAULT_CONFIRMED, FAULT_ACTIVE,
                FAULT_RECOVERED, FAULT_HISTORICAL]

# -- diagnostic event types -------------------------------------------------------
DIAG_EVENT_TYPES = [
    "device_connected", "device_disconnected", "device_recovered",
    "communication_timeout", "firmware_incompatible",
    "controller_restart", "invalid_sensor_reading", "sensor_recovery",
    "configuration_error", "lighting_command_failure",
]

DIAG_SEVERITIES = ["info", "warning", "error"]

# data source labels
SOURCE_LIVE = "live"
SOURCE_SIMULATED = "simulated"
SOURCE_UNAVAILABLE = "unavailable"


def metric(value, unit=None, supported=True, updated_at=None,
           stale=False):
    """One metric reading. supported=False means the metric is not
    available from this source (explicit — never fabricated)."""
    return {"value": value, "unit": unit, "supported": bool(supported),
            "updated_at": updated_at, "stale": bool(stale)}


def unsupported_metric():
    return metric(None, supported=False)


def subsystem_descriptor(subsystem_id, subsystem_type, display_name,
                         device_id=None, data_source=SOURCE_LIVE):
    """Identity block every subsystem reports, healthy or not."""
    return {
        "subsystem_id": subsystem_id,
        "subsystem_type": subsystem_type,
        "display_name": display_name,
        "device_id": device_id,
        "data_source": data_source,
    }


def subsystem_health(descriptor, health, integration_status,
                     last_successful_comm=None, last_telemetry_at=None,
                     uptime_s=None, metrics=None, faults=None,
                     warnings=None, dependencies=None, capabilities=None,
                     last_operation=None, detail=None,
                     software_version=None, firmware_version=None,
                     api_version=None, reason=None):
    """Full health record for one subsystem."""
    return {
        **descriptor,
        "health": health,
        "integration_status": integration_status,
        "health_reason": reason,
        "software_version": software_version,
        "firmware_version": firmware_version,
        "api_version": api_version,
        "last_successful_comm": last_successful_comm,
        "last_telemetry_at": last_telemetry_at,
        "uptime_s": uptime_s,
        "metrics": metrics or {},
        "faults": faults or [],
        "warnings": warnings or [],
        "dependencies": dependencies or [],
        "capabilities": capabilities or [],
        "last_operation": last_operation,
        "detail": detail or {},
    }


def diag_event(event_type, subsystem_id=None, device_id=None,
               severity="info", fault_code=None, message="",
               details=None, correlation_id=None):
    return {"event_type": event_type, "subsystem_id": subsystem_id,
            "device_id": device_id, "severity": severity,
            "fault_code": fault_code, "message": message,
            "details": details or {}, "correlation_id": correlation_id}


def validate_subsystem_health(rec):
    """Return list of validation error strings ([] = valid)."""
    errors = []
    for f in ("subsystem_id", "subsystem_type", "display_name",
              "health", "integration_status", "data_source"):
        if f not in rec:
            errors.append(f"missing field '{f}'")
    if rec.get("health") not in HEALTH_CLASSES:
        errors.append(f"health '{rec.get('health')}' not a "
                      "classification")
    if rec.get("integration_status") not in INTEGRATION_STATUSES:
        errors.append(f"integration_status "
                      f"'{rec.get('integration_status')}' invalid")
    if rec.get("data_source") not in (
            SOURCE_LIVE, SOURCE_SIMULATED, SOURCE_UNAVAILABLE):
        errors.append("data_source must be live|simulated|unavailable")
    for name, m in (rec.get("metrics") or {}).items():
        if not isinstance(m, dict) or "supported" not in m:
            errors.append(f"metric '{name}' missing supported flag")
    return errors
