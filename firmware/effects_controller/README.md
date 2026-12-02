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

## Contract endpoints (`/api/v1/...`)

`identity`, `capabilities`, `status`, `diagnostics`, `config` (GET/POST),
`state`, `effects/play`, `effects/stop`, `alloff`, `test`, `restart`.
Bearer auth via `API_TOKEN`. `accepted` ≠ executed — poll `/state`.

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
`/config` reports the last valid configuration. Outputs always boot OFF;
restoring the record never relights strips (strip re-binding happens on
the next apply; see pin-plumbing note).

## Known limitations (documented deviations)

- FastLED output pins are compile-time; `apply_config` accepts only the
  fixed pin table (`OUTPUT_PINS_INIT`: 18/19/23/27), advertised via
  `/capabilities.pins`. Studio validates against the same table.
  Arbitrary runtime GPIO needs a pin-plumbing refactor — future work.
- Restored config re-populates the output table but strips are re-bound
  on the next `apply_config` (same limitation family).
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

