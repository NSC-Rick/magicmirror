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

## Known limitations (documented deviations)

- FastLED output pins are compile-time; `apply_config` maps outputs onto
  a fixed 4-pin table (`OUTPUT_PINS_INIT`: 18/19/23/27). Arbitrary runtime
  GPIO assignment needs a pin-plumbing refactor — future work.
- `config` persists the revision counter only (Preferences); full output
  persistence is a fast-follow.
- Color order applied is GRB (WS2812B default); order variants deferred.
- `test` patterns: `all_off`, `all_on`, `red/green/blue`, `first_last`
  implemented; `pixel`/`chase`/`zone_id`/`gpio` are accepted stubs.
- No HTTPS — LAN-scoped Bearer token only (documented; TLS on ESP32 is
  possible but heavy — decision deferred to owner).
