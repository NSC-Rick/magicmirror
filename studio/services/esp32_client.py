"""ESP32 Physical Effects Controller client — shared contract client
reusable by Studio and (later) the Pi Runtime, plus a SimulatedEsp32
implementing the identical contract for tests and development.

Communication contract v1.0 (HTTP REST, Bearer token):
  GET  /api/v1/identity      device_id, name, firmware, api_version, hw
  GET  /api/v1/capabilities  effects[], ops[], outputs[], sensors (future)
  GET  /api/v1/status        state, uptime, wifi, heap, active_effects
  GET  /api/v1/diagnostics   extended diagnostics + last command/errors
  GET  /api/v1/config        applied configuration + revision
  POST /api/v1/config        validate+apply atomically; revision bumps
  GET  /api/v1/state         current lighting state
  POST /api/v1/effects/play  {effect_type, output|zone, params, lease_ms}
  POST /api/v1/effects/stop  {output?}
  POST /api/v1/alloff        emergency all-off (precedence over everything)
  POST /api/v1/test          {pattern: all_off|all_on|red|green|blue|
                              pixel|chase|first_last|zone_id|gpio}
  POST /api/v1/restart
Responses are the shared ok/err envelope; ack != physical execution —
`accepted` is distinct from effect state reported by /state."""
import requests


from shared import constants as C
from shared.schemas import ok


class Esp32Error(Exception):
    def __init__(self, message, code="device_error", status=None):
        super().__init__(message)
        self.code = code
        self.status = status


# -- GPIO validation (ESP32-WROOM-32 baseline) --------------------------------
# Safe general-purpose output pins on a standard WROOM-32 dev board.
# Excluded: 6-11 (SPI flash), 34-39 (input only), 0/2/12/15 (boot straps —
# allowed with warning), TX/RX 1/3.
GPIO_SAFE = {4, 5, 13, 14, 16, 17, 18, 19, 21, 22, 23, 25, 26, 27, 32, 33}
GPIO_BOOTSTRAP = {0, 2, 12, 15}
GPIO_INPUT_ONLY = {34, 35, 36, 37, 38, 39}
GPIO_FLASH = {6, 7, 8, 9, 10, 11}

LED_CHIPSETS = ["ws2811", "ws2812b", "ws2815", "sk6812", "none"]
OUTPUT_TYPES = ["addressable", "pwm", "digital", "none"]
COLOR_ORDERS = ["GRB", "RGB", "GRBW", "RGBW", "BRG", "RBG"]


def validate_outputs(outputs, sensors=None):
    """Returns list of error strings (empty = valid). Catches duplicate
    GPIOs, reserved pins, bad chipsets and invalid pixel counts."""
    errors, used = [], {}
    for o in outputs or []:
        oid = o.get("id", "?")
        gpio = o.get("gpio")
        if gpio is None:
            errors.append(f"{oid}: gpio required")
            continue
        gpio = int(gpio)
        if gpio in GPIO_FLASH:
            errors.append(f"{oid}: GPIO{gpio} is flash-reserved")
        elif gpio in GPIO_INPUT_ONLY:
            errors.append(f"{oid}: GPIO{gpio} is input-only")
        elif gpio in GPIO_BOOTSTRAP:
            errors.append(f"{oid}: GPIO{gpio} is a boot-strapping pin "
                          "(allowed but may affect boot)")
        elif gpio not in GPIO_SAFE:
            errors.append(f"{oid}: GPIO{gpio} not in the WROOM-32 safe set")
        if gpio in used:
            errors.append(f"{oid}: GPIO{gpio} also used by {used[gpio]}")
        used[gpio] = oid
        if o.get("type", "addressable") not in OUTPUT_TYPES:
            errors.append(f"{oid}: unknown output type "
                          f"'{o.get('type')}'")
        if o.get("type", "addressable") == "addressable":
            if o.get("chipset", "ws2812b") not in LED_CHIPSETS:
                errors.append(f"{oid}: unknown chipset "
                              f"'{o.get('chipset')}'")
            n = int(o.get("pixels", 0) or 0)
            if not (0 < n <= 2048):
                errors.append(f"{oid}: pixels must be 1..2048")
            if o.get("color_order", "GRB") not in COLOR_ORDERS:
                errors.append(f"{oid}: unknown color_order")
    return errors


def validate_zone_map(zone_map, outputs):
    """Zone mappings: [{zone_id, output_id, start, end, reversed}].
    Overlapping ranges on the same output are flagged but allowed only if
    explicitly marked shared=True (deterministic resolution = listed
    order wins)."""
    errors = []
    out_ids = {o.get("id") for o in outputs or []}
    by_out = {}
    for m in zone_map or []:
        oid, zid = m.get("output_id"), m.get("zone_id")
        if oid not in out_ids:
            errors.append(f"zone {zid}: unknown output '{oid}'")
            continue
        rng = (int(m.get("start", 0)), int(m.get("end", 0)))
        for prev in by_out.get(oid, []):
            if (prev[0] <= rng[1] and rng[0] <= prev[1]
                    and not m.get("shared") and not prev[2]):
                errors.append(
                    f"zone {zid}: pixels {rng[0]}-{rng[1]} overlap "
                    f"{prev[3]} on {oid} — mark shared if intentional")
        by_out.setdefault(oid, []).append((rng[0], rng[1],
                                           bool(m.get("shared")), zid))
    return errors


class Esp32Client:
    """REST client for a physical controller."""

    def __init__(self, base_url, api_token="", timeout=5.0):
        self.base_url = base_url.rstrip("/")
        self.api_token = api_token
        self.timeout = timeout

    def _request(self, method, path, **kw):
        try:
            r = requests.request(
                method, self.base_url + path, timeout=self.timeout,
                headers={"Authorization": f"Bearer {self.api_token}"},
                **kw)
        except requests.Timeout:
            raise Esp32Error(
                f"connection timed out after {self.timeout:g}s",
                "timeout")
        except requests.ConnectionError as e:
            raise Esp32Error(f"unreachable: {e}", "unreachable")
        except requests.RequestException as e:
            raise Esp32Error(f"request failed: {e}", "unreachable")
        try:
            body = r.json()
        except ValueError:
            raise Esp32Error(
                f"malformed response (not JSON) HTTP {r.status_code}",
                "bad_response", r.status_code)
        if not isinstance(body, dict) or "ok" not in body:
            raise Esp32Error(
                f"malformed response (unexpected payload) "
                f"HTTP {r.status_code}", "bad_response", r.status_code)
        if r.status_code >= 400 or body.get("ok") is False:
            e = body.get("error") or {}
            raise Esp32Error(e.get("message", f"HTTP {r.status_code}"),
                             e.get("code", "device_error"), r.status_code)
        return body

    def identity(self):
        return self._request("GET", "/api/v1/identity")

    def capabilities(self):
        return self._request("GET", "/api/v1/capabilities")

    def status(self):
        return self._request("GET", "/api/v1/status")

    def diagnostics(self):
        return self._request("GET", "/api/v1/diagnostics")

    def get_config(self):
        return self._request("GET", "/api/v1/config")

    def apply_config(self, config):
        return self._request("POST", "/api/v1/config", json=config)

    def state(self):
        return self._request("GET", "/api/v1/state")

    def play_effect(self, effect_type, target, params=None, lease_ms=0):
        return self._request("POST", "/api/v1/effects/play", json={
            "effect_type": effect_type, "target": target,
            "params": params or {}, "lease_ms": lease_ms})

    def stop_effect(self, target=None):
        return self._request("POST", "/api/v1/effects/stop",
                             json={"target": target})

    def all_off(self):
        return self._request("POST", "/api/v1/alloff")

    def test_output(self, pattern, **kw):
        return self._request("POST", "/api/v1/test",
                             json={"pattern": pattern, **kw})

    def restart(self):
        return self._request("POST", "/api/v1/restart")


class SimulatedEsp32:
    """In-process controller implementing the same contract — used for
    registered 'simulated'-mode devices, tests and Studio development.
    Clearly reports simulated: True everywhere."""

    FIRMWARE = "sim-fw/1.0.0"

    def __init__(self, device=None, api_token=""):
        self.device_id = getattr(device, "id", "sim-esp32")
        self.name = getattr(device, "name", "Simulated ESP32")
        self.api_token = api_token
        self.config = {"outputs": [], "zone_map": [], "revision": 0}
        self.active = []          # [{effect_type,target,params,lease_ms}]
        self.all_off_latched = False
        self.last_command = None
        self.boot_count = 0
        self._fails = set()       # op names forced to fail (test hooks)

    def _ack(self, op):
        self.last_command = {"op": op, "at": __import__("time").time()}

    def _maybe_fail(self, op):
        if op in self._fails:
            raise Esp32Error(f"simulated failure: {op}", "simulated_fault")

    def identity(self):
        self._maybe_fail("identity")
        self._ack("identity")
        return ok({"device_id": self.device_id, "name": self.name,
                   "firmware": self.FIRMWARE,
                   "api_version": C.LIGHTING_API_VERSION,
                   "hardware": "simulated-esp32", "simulated": True})

    def capabilities(self):
        self._maybe_fail("capabilities")
        self._ack("capabilities")
        # Advertise the firmware subset honestly — contract has 24.
        supported = ["off", "solid", "fade_in", "fade_out", "breathing",
                     "chase", "comet", "twinkle", "all_off"]
        return ok({"simulated": True,
                   "api_version": C.LIGHTING_API_VERSION,
                   "firmware": self.FIRMWARE,
                   "effects": [e for e in supported
                               if e in C.LIGHTING_EFFECTS or e == "all_off"],
                   "ops": ["identity", "capabilities", "status",
                           "diagnostics", "config", "state",
                           "effects/play", "effects/stop", "alloff",
                           "test", "restart"],
                   "chipsets": LED_CHIPSETS[:-1],
                   "sensors": []})

    def status(self):
        self._ack("status")
        return ok({"simulated": True, "state": "ready",
                   "uptime_s": 3600 + self.boot_count,
                   "wifi": {"ssid": "sim-net", "rssi": -42,
                            "ip": "simulated"},
                   "heap_free": 180000, "heap_min": 150000,
                   "active_effects": len(self.active),
                   "all_off": self.all_off_latched,
                   "config_revision": self.config["revision"]})

    def diagnostics(self):
        self._ack("diagnostics")
        return ok({"simulated": True,
                   "firmware": self.FIRMWARE,
                   "api_version": C.LIGHTING_API_VERSION,
                   "uptime_s": 3600 + self.boot_count,
                   "boot_count": self.boot_count,
                   "reset_reason": "power_on",
                   "outputs": [o.get("id") for o in
                               self.config["outputs"]],
                   "last_command": self.last_command,
                   "comm_errors": 0, "effect_errors": 0,
                   "est_led_current_ma": "n/a (simulated)",
                   "config_revision": self.config["revision"]})

    def get_config(self):
        self._ack("get_config")
        return ok(dict(self.config, simulated=True))

    def apply_config(self, config):
        self._maybe_fail("config")
        errs = (validate_outputs(config.get("outputs")) +
                validate_zone_map(config.get("zone_map", []),
                                  config.get("outputs", [])))
        if errs:
            raise Esp32Error("; ".join(errs), C.ERR_VALIDATION)
        # atomic: validate-then-swap; never partially applied
        self.config = {"outputs": config.get("outputs", []),
                       "zone_map": config.get("zone_map", []),
                       "revision": self.config["revision"] + 1}
        self._ack("apply_config")
        return ok({"applied": True, "revision": self.config["revision"]})

    def state(self):
        self._ack("state")
        return ok({"simulated": True, "all_off": self.all_off_latched,
                   "effects": list(self.active)})

    def play_effect(self, effect_type, target, params=None, lease_ms=0):
        self._maybe_fail("effects/play")
        caps = self.capabilities()["data"]["effects"]
        if effect_type not in caps and effect_type != "off":
            raise Esp32Error(
                f"effect '{effect_type}' not supported by firmware "
                f"{self.FIRMWARE}", C.ERR_UNSUPPORTED)
        self.all_off_latched = False
        merged = {**C.lighting_effect_param_defaults(effect_type),
                  **(params or {})}
        entry = {"uid": __import__("uuid").uuid4().hex[:8],
                 "effect_type": effect_type, "target": target,
                 "params": merged, "lease_ms": int(lease_ms or 0),
                 "accepted": True}
        self.active.append(entry)
        self._ack("play_effect")
        return ok({"accepted": True, "effect": entry})

    def stop_effect(self, target=None):
        self.active = [a for a in self.active
                       if target and a["target"] != target] \
            if target else []
        self._ack("stop_effect")
        return ok({"stopped": True})

    def all_off(self):
        self.active = []
        self.all_off_latched = True
        self._ack("all_off")
        return ok({"all_off": True, "latched": True})

    def test_output(self, pattern, **kw):
        self._ack("test_output")
        return ok({"accepted": True, "pattern": pattern,
                   "simulated": True})

    def restart(self):
        self.active = []
        self.all_off_latched = True   # safe default after reboot
        self.boot_count += 1
        self._ack("restart")
        return ok({"restarting": True, "simulated": True})


class LeaseManager:
    """Studio-side command ownership + lease renewal.

    The firmware/sim lease is keyed on last-command time: ANY contract
    command renews every active effect's lease. So renewal = a periodic
    lightweight re-play of the session's active effects (which also
    re-asserts ownership). Rules:
    - one Studio owner session per device (409 on competing claim)
    - renewals never fire while blackout/all_off is latched and never
      restart an effect — they only re-assert already-active entries
    - release() stops renewal; the controller's own lease then expires
      naturally => safe shutdown on session loss.
    A future Pi Runtime owner uses the same class — Studio is not
    required for autonomous operation.
    """
    def __init__(self):
        self._owners = {}          # device_id -> {"owner","effects","until"}
        import threading
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def claim(self, device, owner_id):
        with self._lock:
            cur = self._owners.get(device.id)
            if cur and cur["owner"] != owner_id:
                return False
            self._owners[device.id] = {"owner": owner_id, "effects": {},
                                       "device": device}
            return True

    def release(self, device_id, owner_id):
        with self._lock:
            cur = self._owners.get(device_id)
            if cur and cur["owner"] == owner_id:
                del self._owners[device_id]
                return True
            return False

    def track(self, device_id, owner_id, effect_entry):
        with self._lock:
            cur = self._owners.get(device_id)
            if cur and cur["owner"] == owner_id:
                cur["effects"][effect_entry.get("uid")] = effect_entry

    def untrack(self, device_id):
        with self._lock:
            cur = self._owners.get(device_id)
            if cur:
                cur["effects"] = {}

    def owner_of(self, device_id):
        cur = self._owners.get(device_id)
        return cur["owner"] if cur else None

    def _loop(self):
        while not self._stop.wait(10):   # renew well under the 30 s lease
            with self._lock:
                owners = list(self._owners.values())
            for o in owners:
                try:
                    ctrl = get_esp32(o["device"])
                    st = ctrl.state().get("data", {})
                    if st.get("all_off"):      # blackout latched: stop
                        with self._lock:       # renewing; never re-light
                            o["effects"] = {}
                        continue
                    for fx in list(o["effects"].values()):
                        ctrl.play_effect(fx["effect_type"], fx["target"],
                                         fx["params"], fx["lease_ms"])
                except Exception:
                    pass                        # next tick retries


lease_manager = LeaseManager()


_sim_esp32 = {}


def get_esp32(device):
    """Factory — mirrors get_adapter(): simulated devices get a cached
    in-process controller; live devices get the REST client."""
    if device.mode == "live":
        return Esp32Client(device.base_url, device.api_token)
    if device.id not in _sim_esp32:
        _sim_esp32[device.id] = SimulatedEsp32(device)
    return _sim_esp32[device.id]


def drop_esp32(device_id):
    _sim_esp32.pop(device_id, None)
