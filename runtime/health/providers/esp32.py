"""ESP32 Physical Effects Controller diagnostic provider.

Speaks the documented ESP32 REST contract (see
studio/services/esp32_client.py docstring — the same contract, a thin
runtime-side client since the Studio package is not a runtime dep).

Live path: Esp32HttpClient (requests, bearer auth, bounded timeouts).
Simulated path: SimEsp32Client adapts the in-process Coprocessor to the
same envelope shapes — provider logic is identical either way.
"""
import time

import requests

from shared import constants as C
from shared import diagnostics_contract as DC
from shared.schemas import ok
from ..engine import DiagError, DiagnosticProvider


# -- transport clients ----------------------------------------------------------

class Esp32HttpClient:
    """Diagnostic read-only client for a physical controller."""

    simulated = False

    def __init__(self, host, port=80, api_token="", timeout=4.0):
        self.base_url = f"http://{host}:{port}".rstrip("/")
        self.api_token = api_token
        self.timeout = timeout

    def _get(self, path):
        try:
            r = requests.get(
                self.base_url + path, timeout=self.timeout,
                headers={"Authorization": f"Bearer {self.api_token}"})
        except requests.Timeout:
            raise DiagError(f"timed out after {self.timeout:g}s",
                            "timeout")
        except requests.RequestException as e:
            raise DiagError(str(e), "unreachable")
        try:
            body = r.json()
        except ValueError:
            raise DiagError(f"malformed response HTTP {r.status_code}",
                            "bad_response")
        if not isinstance(body, dict) or "ok" not in body:
            raise DiagError("unexpected payload shape", "bad_response")
        if r.status_code == 404:
            raise DiagError("endpoint unsupported", "unsupported")
        if r.status_code >= 400 or body.get("ok") is False:
            e = body.get("error") or {}
            raise DiagError(e.get("message", f"HTTP {r.status_code}"),
                            e.get("code", "device_error"))
        return body

    def identity(self):
        return self._get("/api/v1/identity")

    def status(self):
        return self._get("/api/v1/status")

    def diagnostics(self):
        return self._get("/api/v1/diagnostics")

    def state(self):
        return self._get("/api/v1/state")

    def get_config(self):
        return self._get("/api/v1/config")

    def sensors(self):
        return self._get("/api/v1/sensors")


class SimEsp32Client:
    """Adapts the in-process Coprocessor to the REST contract shape —
    honest simulated telemetry, every payload flagged simulated."""

    simulated = True
    FIRMWARE = "sim-fw/1.1.0"

    def __init__(self, coprocessor=None):
        self.coprocessor = coprocessor
        self.started_at = time.time()
        self.boot_count = 1
        self._fails = set()          # method names forced to fail
        self._offline = False
        self.comm_errors = 0
        self.fx_errors = 0
        self.last_command = "none"

    # -- test hooks -------------------------------------------------------------
    def set_offline(self, off=True):
        self._offline = off

    def restart(self):
        self.started_at = time.time()
        self.boot_count += 1

    def _check(self, op):
        if self._offline or op in self._fails:
            raise DiagError(f"simulated failure: {op}", "unreachable")

    # -- contract surface ----------------------------------------------------------
    def identity(self):
        self._check("identity")
        return ok({"device_id": "sim-esp32", "name": "Simulated ESP32",
                   "firmware": self.FIRMWARE,
                   "api_version": C.LIGHTING_API_VERSION,
                   "hardware": "simulated-esp32",
                   "mac": "02:00:00:00:00:01", "simulated": True})

    def status(self):
        self._check("status")
        return ok({"state": "ready",
                   "uptime_s": round(time.time() - self.started_at, 1),
                   "wifi": {"ssid": "sim-net", "rssi": -42,
                            "ip": "simulated"},
                   "heap_free": 180000, "heap_min": 150000,
                   "active_effects": 0, "all_off": True,
                   "config_revision": 0, "boot_count": self.boot_count,
                   "simulated": True})

    def diagnostics(self):
        self._check("diagnostics")
        return ok({"firmware": self.FIRMWARE,
                   "api_version": C.LIGHTING_API_VERSION,
                   "uptime_s": round(time.time() - self.started_at, 1),
                   "boot_count": self.boot_count,
                   "reset_reason": "simulated_boot",
                   "last_command": self.last_command,
                   "last_cmd_ms": 0,
                   "comm_errors": self.comm_errors,
                   "effect_errors": self.fx_errors,
                   "config_revision": 0, "simulated": True})

    def state(self):
        self._check("state")
        zones = {}
        if self.coprocessor is not None:
            try:
                zones = self.coprocessor.status().get("zones", {})
            except Exception:
                zones = {}
        return ok({"all_off": True, "effects": [], "zones": zones,
                   "simulated": True})

    def get_config(self):
        self._check("get_config")
        return ok({"revision": 0, "global_brightness": 25,
                   "outputs": [], "zone_map": [], "simulated": True})

    def sensors(self):
        self._check("sensors")
        return ok({"sensors": [
            {"id": "pir1", "type": "pir", "interface": "gpio13",
             "configured": True, "commissioned": True,
             "reading": 0, "unit": "bool", "valid": True,
             "last_transition_s": 0, "invalid_count": 0,
             "simulated": True},
            {"id": "tof1", "type": "tof", "interface": "i2c:0x29",
             "configured": False, "commissioned": False,
             "reading": None, "unit": "mm", "valid": False,
             "invalid_count": 0, "simulated": True},
        ], "simulated": True})


# -- provider ---------------------------------------------------------------------

class Esp32Provider(DiagnosticProvider):
    """One instance per controller. Collects the full diagnostic surface
    each cycle: identity, status, diagnostics, state, config, sensors."""

    subsystem_type = "esp32_controller"
    FAULT_CODES = ["device_unreachable", "firmware_incompatible",
                   "controller_comm_errors", "lighting_command_failure",
                   "invalid_sensor_reading"]

    def __init__(self, client, device_id=None, display_name=None):
        self.client = client
        self.device_id = device_id or "esp32-1"
        self.subsystem_id = f"esp32:{self.device_id}"
        self.display_name = display_name or "ESP32 Effects Controller"
        self.data_source = (DC.SOURCE_SIMULATED if client.simulated
                            else DC.SOURCE_LIVE)
        self._last_uptime = None
        self._last_boot = None
        self._last_comm_err = 0
        self._last_fx_err = 0

    def collect(self):
        ident = self.client.identity().get("data", {})
        status = self.client.status().get("data", {})
        diag = self.client.diagnostics().get("data", {})
        state = self.client.state().get("data", {})
        cfg = self.client.get_config().get("data", {})
        try:
            sensors = self.client.sensors().get("data", {})
            sensors_supported = True
        except DiagError as e:
            if e.code != "unsupported":
                raise
            sensors, sensors_supported = {}, False

        now_metrics = {
            "wifi_rssi_dbm": DC.metric(
                (status.get("wifi") or {}).get("rssi"), "dBm",
                supported=bool((status.get("wifi") or {}).get("rssi"))),
            "uptime_s": DC.metric(status.get("uptime_s"), "s",
                                  supported=status.get("uptime_s")
                                  is not None),
            "heap_free_bytes": DC.metric(status.get("heap_free"), "B"),
            "heap_min_bytes": DC.metric(status.get("heap_min"), "B",
                                        supported=status.get("heap_min")
                                        is not None),
            "active_effects": DC.metric(status.get("active_effects"),
                                        "count"),
            "comm_errors_total": DC.metric(diag.get("comm_errors"),
                                           "count"),
            "effect_errors_total": DC.metric(diag.get("effect_errors"),
                                             "count"),
            "config_revision": DC.metric(
                cfg.get("revision", status.get("config_revision")),
                "rev"),
            "boot_count": DC.metric(
                status.get("boot_count", diag.get("boot_count")),
                "count",
                supported=(status.get("boot_count") is not None or
                           diag.get("boot_count") is not None)),
        }
        events, candidates, warnings = [], [], []

        # controller restart: uptime regression or boot_count bump
        up = status.get("uptime_s")
        boot = status.get("boot_count", diag.get("boot_count"))
        if (self._last_uptime is not None and up is not None and
                up < self._last_uptime - 5) or (
                self._last_boot is not None and boot is not None and
                boot > self._last_boot):
            events.append(DC.diag_event(
                "controller_restart", severity="warning",
                message=f"controller restarted "
                        f"(uptime {self._last_uptime}s -> {up}s)"))
        self._last_uptime = up
        self._last_boot = boot

        # firmware API compatibility (major version must match)
        api_v = str(ident.get("api_version", ""))
        compat = api_v.split(".")[0] == \
            C.LIGHTING_API_VERSION.split(".")[0]
        if not compat:
            candidates.append({
                "code": "firmware_incompatible", "severity": "error",
                "message": f"api {api_v or '?'} incompatible — expected "
                           f"{C.LIGHTING_API_VERSION}.x",
                "details": {"api_version": api_v,
                            "expected": C.LIGHTING_API_VERSION}})
            warnings.append("firmware api_version incompatible")

        # firmware-reported error counters (deltas only)
        ce, fe = diag.get("comm_errors") or 0, \
            diag.get("effect_errors") or 0
        if ce > self._last_comm_err:
            candidates.append({
                "code": "controller_comm_errors", "severity": "warning",
                "message": f"controller comm_errors +{ce - self._last_comm_err}",
                "details": {"total": ce}})
        if fe > self._last_fx_err:
            candidates.append({
                "code": "lighting_command_failure", "severity": "error",
                "message": f"controller effect_errors +{fe - self._last_fx_err}",
                "details": {"total": fe}})
        self._last_comm_err, self._last_fx_err = ce, fe

        # sensors — unconfigured listed, invalid readings faulted
        sensor_list = sensors.get("sensors") or []
        bad = [s for s in sensor_list
               if s.get("configured") and s.get("valid") is False and
               s.get("commissioned")]
        if bad:
            candidates.append({
                "code": "invalid_sensor_reading", "severity": "warning",
                "message": f"{len(bad)} sensor(s) reporting invalid "
                           "readings",
                "details": {"sensors": [s.get("id") for s in bad]}})

        # missing sensors endpoint = unsupported capability, not a warning

        health = DC.HEALTH_HEALTHY
        reason = None
        if not compat:
            health = DC.HEALTH_DEGRADED
            reason = "firmware api_version incompatible"
        elif status.get("all_off") and diag.get("reset_reason") in (
                "panic", "watchdog", "brownout"):
            health = DC.HEALTH_DEGRADED
            reason = f"last reset: {diag['reset_reason']}"

        return {
            "info": {"uptime_s": up,
                     "firmware_version": ident.get("firmware"),
                     "api_version": api_v,
                     "software_version": ident.get("firmware")},
            "health": health, "reason": reason,
            "integration_status": (
                DC.INTEGRATION_INCOMPATIBLE if not compat else
                DC.INTEGRATION_COMMISSIONED),
            "warnings": warnings,
            "metrics": now_metrics,
            "fault_candidates": candidates,
            "managed_fault_codes": self.FAULT_CODES,
            "events": events,
            "capabilities": ["identity", "status", "diagnostics",
                             "state", "config"] +
                            (["sensors"] if sensors_supported else []),
            "last_operation": diag.get("last_command"),
            "detail": {
                "device_id": ident.get("device_id"),
                "name": ident.get("name"),
                "hardware": ident.get("hardware"),
                "mac": ident.get("mac"),
                "wifi": status.get("wifi") or {},
                "ip": (status.get("wifi") or {}).get("ip"),
                "reset_reason": diag.get("reset_reason"),
                "last_command": diag.get("last_command"),
                "last_cmd_ms": diag.get("last_cmd_ms"),
                "all_off": status.get("all_off"),
                "global_brightness": cfg.get("global_brightness"),
                "outputs": cfg.get("outputs") or [],
                "outputs_note": "commanded configuration — physical "
                                "output not independently verified",
                "zone_map": cfg.get("zone_map") or [],
                "effects": state.get("effects") or [],
                "sensors_supported": sensors_supported,
                "sensors": sensor_list,
            },
        }


class NotConfiguredEsp32Provider(DiagnosticProvider):
    """Present in the registry so the UI can say 'not configured'
    instead of silently omitting the subsystem."""

    subsystem_type = "esp32_controller"
    data_source = DC.SOURCE_UNAVAILABLE

    def __init__(self):
        self.subsystem_id = "esp32:unconfigured"
        self.display_name = "ESP32 Effects Controller"
        self.device_id = None

    def collect(self):
        return {"info": {}, "health": DC.HEALTH_UNKNOWN,
                "reason": "no esp32 transport configured",
                "integration_status": DC.INTEGRATION_NOT_CONFIGURED,
                "metrics": {}, "detail": {}, "fault_candidates": [],
                "managed_fault_codes": []}


def build_esp32_providers(runtime):
    """Providers from runtime config — esp32.devices[] preferred, legacy
    host/port/api_token fields as a single device, simulated transport
    maps to the in-process coprocessor."""
    cfg = getattr(runtime.config, "esp32", {}) or {}
    transport = cfg.get("transport", "simulated")
    timeout = float((getattr(runtime.config, "health", {}) or {})
                    .get("timeout_s", 4))
    if transport == "http":
        devices = list(cfg.get("devices") or [])
        if not devices and cfg.get("host"):
            devices = [{"device_id": "esp32-1", "host": cfg["host"],
                        "port": cfg.get("port", 80),
                        "api_token": cfg.get("api_token", "")}]
        return [Esp32Provider(
            Esp32HttpClient(d["host"], int(d.get("port", 80)),
                            d.get("api_token", ""), timeout=timeout),
            device_id=d.get("device_id") or f"esp32-{i + 1}",
            display_name=d.get("name") or "ESP32 Effects Controller")
            for i, d in enumerate(devices)]
    if transport == "simulated" and runtime.esp32 is not None:
        return [Esp32Provider(SimEsp32Client(runtime.esp32),
                              device_id="sim-esp32")]
    return [NotConfiguredEsp32Provider()]
