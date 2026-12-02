# ESP32 Commissioning Guide (Windows)

## Stage A — Controller only (ESP32 + USB cable)

1. Install: Python 3.11+, Git, [VS Code] or `pip install platformio`, and the
   **CP210x/CH340 USB-serial driver** for your board.
2. `cd firmware\effects_controller`
3. `copy src\config_secrets.example.h src\config_secrets.h` — edit:
   `WIFI_SSID`, `WIFI_PASS`, `DEVICE_NAME`, `API_TOKEN` (long random string —
   reuse it when registering the device in Studio).
4. Plug the ESP32 in. `pio device list` → note the COM port (e.g. `COM5`).
5. `pio run` — must finish `SUCCESS`. If it fails on board detection, check
   the driver and cable (must be a data cable, not charge-only).
6. `pio run -t upload --upload-port COM5`
7. `pio device monitor -b 115200` — watch for `IP: 192.168.x.x`. Note it.
   If it never connects: SSID/pass typo, or a 5 GHz network (ESP32 is
   **2.4 GHz only**).
8. Start Studio (`deployment\windows\run.bat` or `studio\venv\Scripts\python
   -m studio.app`).
9. Register: `POST /esp32/api/register` `{"name":"FX-01","host":"<ip>",
   "port":80,"api_token":"<same token>"}` — or via Device Manager UI.
10. `POST /esp32/api/<id>/test-connection` → `compatible: true` and the
    device becomes `commissioned`. `GET /esp32/api/<id>/capabilities`
    lists the firmware effect set; `GET .../diagnostics` reports heap,
    uptime, reset reason (simulated devices are labeled `simulated:true`).
11. `POST /esp32/api/<id>/test` `{"pattern":"gpio","gpio":2}` — flashes the
    onboard LED (GPIO2 on most dev boards; absent on some — documented).

## Stage B — Physical lighting

> **Power:** never feed a strip from the ESP32 5 V pin or USB. Use an
> external 5 V/12 V supply sized for the strip (~60 mA/LED max), common
> ground to the ESP32 GND, and a 74AHCT125/74HCT245 level shifter on the
> data line for 5 V strips (recommended for WS2815 12 V too).

```
ESP32 GPIO18 ──[470Ω]──[level shifter]──▶ strip DIN
ESP32 GND ──────────────────────────────▶ PSU GND ── strip GND
PSU +5V/12V ────────────────────────────▶ strip V+
330–1000 µF cap across strip power at the strip end
```

12. Configure an output: `POST /esp32/api/<id>/config`
    `{"outputs":[{"id":"out1","gpio":18,"chipset":"ws2812b","pixels":60,
    "color_order":"GRB","max_brightness":40}],"zone_map":[]}` — Studio
    validates GPIO/pixels **before** anything is sent (`config_state`
    goes `pending` → `synced` on controller ack, `failed` on error).
13. Map a zone: `POST /esp32/api/<id>/zone-map`
    `{"zone_id":"zone-perimeter","output_id":"out1","start":0,"end":59}`
14. `POST .../test` `{"pattern":"first_last","output_id":"out1"}` — first
    pixel green, last red. Wrong colors → change `color_order` (step 12).
    Wrong end → `"reversed":true` on the mapping.
15. `POST /esp32/api/<id>/play`
    `{"effect_type":"chase","target":{"output_id":"out1","start":0,
    "end":59},"params":{"color":"#EAB85E","speed":1.5}}`
16. `POST /esp32/api/<id>/alloff` — lights out, latched.
17. Kill Studio mid-effect → the effect self-stops when `lease_ms`
    (default 30 s) expires. `POST .../restart` → boots dark.

## Troubleshooting

| Symptom | Cause / fix |
|---|---|
| No COM port | driver missing; charge-only USB cable |
| Upload fails | wrong `--upload-port`; hold BOOT during connect |
| `wifi.connecting` forever | 5 GHz SSID, bad credentials, weak signal |
| 401 unauthorized | `API_TOKEN` mismatch (config_secrets.h vs device record) |
| unreachable | IP changed (DHCP) — re-check serial log or reserve lease |
| `incompatible` | firmware `API_VERSION` major ≠ contract `LIGHTING_API_VERSION` |
| `validation_error` on config | GPIO reserved/dup/pixel count — read the message, fix `outputs` |
| Colors swapped | `color_order` GRB vs RGB |
| Reversed strip | `zone_map.reversed` or re-map start/end |
| Flicker/brownouts | undersized PSU, missing common ground/level shifter |
| Config `failed` | controller rejected it — last good config untouched |
