# ESP32 Physical Effects Controller — Firmware

Contract v1.0 client-facing counterpart: `studio/services/esp32_client.py`.

## Build

```powershell
cd firmware\effects_controller
pip install platformio
copy src\config_secrets.example.h src\config_secrets.h   # edit values first
pio run                    # build
pio run -t upload          # flash (ESP32 connected via USB)
pio device monitor         # serial diagnostics @115200 — prints IP
```

Config layout (since v0.3.2): `config_secrets.h` carries **credentials
only** (`WIFI_SSID`, `WIFI_PASS`, `API_TOKEN` — all three required, build
fails with `#error` if any is missing). Hardware defaults live in the
committed `src/config_defaults.h` (`DEVICE_ID`, `DEVICE_NAME`,
`OUTPUT_PINS_INIT`, opt-in `DIAG_LED_PIN`); any of those may also be
overridden inside `config_secrets.h`. Dependencies are pinned
(`FastLED 3.10.10`, `ArduinoJson 7.4.3`, platform `espressif32@6.5.0`)
and CI compiles every firmware change (`.github/workflows/firmware.yml`)
using the example secrets — no real credentials are needed or committed.

## Contract endpoints (`/api/v1/...`)

`identity`, `capabilities`, `status`, `diagnostics`, `config` (GET/POST),
`state`, `effects/play`, `effects/stop`, `alloff`, `test`, `restart`,
`sensors` (v0.6 — extensible per-sensor records:
configured/commissioned/reading/unit/valid/last_transition).
Bearer auth via `API_TOKEN`. `accepted` ≠ executed — poll `/state`.
v0.6 additive fields: `mac` + `boot_count` in `identity`, `mac`,
`boot_count`, `last_cmd_ms` in `status` — no breaking changes;
older SHDE versions treat missing fields as unsupported.

## Safety

- Outputs OFF at boot (`allOffLatched`); conservative 25% global ceiling.
- `alloff` clears everything and takes precedence over queued work.
- `lease_ms` (default 30 s): if no command arrives within the lease, the
  effect self-terminates — Studio/Pi need not stay connected.
- No auto-resume of effects after reboot.
- Firmware validates config fully before applying (never partial).

## Firmware effect set (baseline)

`off, solid, fade_in, fade_out, breathing, chase, comet, twinkle, all_off`
— the §18 priority list. Unsupported contract effects → `unsupported`
error, never substituted. Remaining 16 effects: fast-follow.

## Configuration persistence

Validated output config is persisted to NVS (`Preferences`) on every
`apply_config` and restored at boot — the revision counter survives and
`/config` reports the last valid configuration. Because controllers are
registered once at setup, a restored configuration binds strips
immediately; outputs still always boot **OFF** (allOff latched).

## FastLED controller lifecycle

FastLED 3.10 has no controller-release API, so controllers are **never**
registered dynamically: each output slot is bound once in `setup()` to
its fixed pin (18/19/23/27) and owns a dedicated 128-px region of the
shared `leds` buffer. `apply_config` therefore only validates and swaps
the output table — no re-registration, no dangling buffers, no leaks —
and always blacks out first. Per-slot pixel cap: 128 (total 512).

## Known limitations (documented deviations)

- FastLED output pins are compile-time; `apply_config` requires slot *i*
  to use `OUTPUT_PINS_INIT[i]` (default 18/19/23/27), advertised via
  `/capabilities.pins`. Studio validates against the same table.
  Arbitrary runtime GPIO needs a pin-plumbing refactor — future work.
- Color order applied is GRB (WS2812B default); advertised as the only
  order until per-order plumbing lands.
- `test` patterns implemented: `all_off`, `all_on`, `red`, `green`,
  `blue`, `first_last`, `pixel`. Everything else → explicit
  `unsupported` error (never a fake ack).
- Firmware effect set (advertised honestly via `/capabilities.effects`):
  `off, solid, fade_in, fade_out, breathing, chase, comet, twinkle`.
  `rainbow` is not a contract effect id — the contract uses
  `palette_cycle`; firmware may add it under that id in a fast-follow.
- No HTTPS — LAN-scoped Bearer token only; do not expose the controller
  off the trusted local network.
- Command lease: `lease_ms` renews on ANY contract command (last-command
  timestamp). Studio's LeaseManager re-plays active effects every ~10 s
  during claimed sessions; session loss → lease expiry → safe stop.

