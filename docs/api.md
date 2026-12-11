# Magic Mirror Runtime API — v1

Base URL: `http://<pi-host>:<port>/api/v1`

## Authentication

Every request requires a bearer token matching `api_token` in the runtime's
`config.yaml`:

```text
Authorization: Bearer <device-api-token>
```

## Request conventions

- `X-Correlation-ID` (optional): echoed back in the response envelope.
- `X-Command-ID` (optional, mutating verbs): idempotency key — a replayed ID
  within 60s is rejected with `409 duplicate_command`.
- Response envelope:
  - success: `{"ok": true, "data": {...}, "correlation_id": "..."}`
  - failure: `{"ok": false, "error": {"code": "...", "message": "..."}}`
- Error codes: `unauthorized`, `validation_error`, `not_found`, `conflict`,
  `duplicate_command`, `invalid_state_transition`, `asset_missing`,
  `checksum_mismatch`, `payload_too_large`, `runtime_busy`, `internal_error`.

## Endpoints

| Method | Path | Description |
|---|---|---|
| GET | `/health` | Liveness: runtime name, version, device id, uptime |
| GET | `/status` | State machine state, active character, current asset, volume, running experience |
| GET | `/diagnostics` | CPU, memory, CPU temp, free storage, backend, safe config |
| GET | `/capabilities` | Playback formats, volume, experiences, restart support, orientation |
| GET | `/events?limit=` | Structured runtime event log (ring buffer) |
| GET | `/assets` | Deployed asset index |
| GET | `/assets/{id}` | Single asset metadata |
| POST | `/assets/upload` | Multipart upload (`file` + form meta incl. `asset_id`, `checksum_sha256`). Stored via temp file + atomic rename; checksum-verified |
| POST | `/playback/play` | `{asset_id}` or `{path}` (media-dir only), `loop`, `media_type`; response includes `playback` lifecycle block |
| POST | `/playback/stop` | Stop current playback |
| POST | `/playback/black` | Stop, show black frame on the persistent surface, force DORMANT; response includes `{black, surface}` — `surface: "black_frame"` confirms the frame rendered, `"stopped"` means the asset was unavailable |
| POST | `/playback/volume` | `{volume: 0-100}` |
| POST | `/character/select` | `{character_id}` |
| POST | `/experiences/deploy` | `{experience: {id, name, steps:[...]}}` — persisted |
| POST | `/experiences/execute` | `{experience_id}` or inline `{experience}`; `409 runtime_busy` if running |
| POST | `/experiences/stop` | Cancel running sequence |
| POST | `/experiences/definition` | Deploy a published directed definition `{definition}` (Experience→Scenes→Cues); persisted + re-deployed at boot |
| GET | `/experiences/director` | Experience Director snapshot: presence, active exec (id/version/scene/stage/elapsed, pending/active/completed/failed cues), resources, subsystem availability, cooldown |
| POST | `/experiences/start` | `{experience_id?, scene_id?, auto?}` — begin the deployed (or named) published experience; `409 busy` when one is active |
| POST | `/experiences/abort` | Graceful abort → safe state |
| POST | `/experiences/depart` | Request graceful departure path (departure scene if defined, else abort) |
| POST | `/experiences/estop` | `{reason?}` — immediate orchestration cancel + safe state |
| POST | `/experiences/event` | `{type, source?, data?}` — inject a normalized event (presence, cue completions, sensor hits, manual triggers) |
| GET | `/experiences/log?limit=&exec_id=` | Director-relevant execution log slice (bounded ring), filterable by execution id |
| GET | `/audio/status` | AudioEngine snapshot: backend/simulated, buses (+`soloed`/`solo_active`), duck state, live instances, groups, output devices, `media_link` diagnostics (`effective_pct`/`pushed_pct`/`player_pct` — requested→effective→applied for embedded video audio) |
| POST | `/audio/play` | `{asset_id|path, bus, loop, gain, duration_s, fade_in_ms, dialogue}` → instance id |
| POST | `/audio/stop` | `{instance?|bus?|fade_out_ms?}` → count stopped |
| POST | `/audio/stop_all` | Silence every bus |
| POST | `/audio/volume` | `{level, bus?}` — `master` or any logical bus |
| POST | `/audio/mute` | `{muted, bus?}` |
| POST | `/audio/solo` | `{bus, soloed}` — solo gates every other non-master bus silent |
| POST | `/audio/ducking` | Merge ducking policy `{enabled, targets, trigger_buses, amount_pct, attack_ms, release_ms}` |
| POST | `/audio/test` | `{bus, asset_id|path, duration_s}` — explicit hardware test (no fabricated tones) |
| POST | `/events/simulate` | `{event, params}` — e.g. `presence`, `presence_lost` |
| POST | `/animation/state` | `{state, character_id?}` — drive the animation lifecycle to a runtime state (validated against transitions) |
| POST | `/characters/deploy` | `{profile}` — persist a character animation profile (categories → assets, selection modes, transitions, lighting cues) |
| GET | `/characters` | Deployed animation profiles + active character |
| DELETE | `/characters/{id}` | Remove a deployed animation profile |
| GET | `/display/status` | Detected geometry (effective post-rotation size, native mode, transform, session type), configured display state, backend name + `backend_geometry` (last applied render calc), playback status |
| GET/POST | `/display/config` | Read/update scaling (`fit|fill|stretch`), `scale` 50–150, `offset_x/y` ±display-dimension per axis (±1080/±1920 on a 1080×1920 portrait; v0.6.4+ — was fixed ±500), `hide_cursor`, `background`, `persistent_underlay` (black underlay surface covering vout transition gaps — v0.6.1); persisted to `.display.json` + config. POST returns `applied` = `{applied_now, pending, unsupported}` — e.g. non-black `background_color` is reported unsupported, offsets restart playback at the current position |
| POST | `/display/refresh` | Re-probe display/compositor geometry without restart (use after OS rotation/resolution change); returns `refreshed`, `detection`, `display` |
| POST | `/display/test` | `{seconds?}` — render a real calibration pattern fullscreen (boundary, centerlines+crosshair, corner brackets, safe-area outline, orientation arrow, resolution readout); auto-restores black after `seconds` (max 120); refused in maintenance |
| GET | `/display/screenshot` | Authenticated PNG capture; `X-Capture-Method`/`X-Capture-Timestamp`/`X-Capture-Warning` headers. `503 capture_failed` when no method works; `X-Capture-Warning` reports Wayland/hw-plane limitations. On Wayland sessions only `grim` is attempted (X11 tools can't see Wayland surfaces) |
| POST | `/system/maintenance` | Enter maintenance: stop playback, destroy the vout surface, suspend sequences + sensor wake, API stays up; response includes `surface_released` |
| POST | `/system/resume` | Leave maintenance: restore black surface → DORMANT; response includes `surface_released`, `black`, `surface` |
| GET | `/esp32/status` | Coprocessor interface status (`simulated` vs real, zones, capabilities) |
| POST | `/esp32/simulate` | `{event, params}` — inject a simulated ESP32 event (presence/motion/light/button) |
| POST | `/esp32/command` | `{command, zone?, params?}` — lighting commands: `set_scene`, `set_brightness`, `set_color`, `start_effect`, `stop_effect`, `lighting_dormant`; zones `glass_leds`/`halo` |
| GET | `/health/system` | SHDE overview: overall health class, per-subsystem summaries, counts, collection timestamps |
| GET | `/health/subsystems` | Full contract health records for every registered subsystem |
| GET | `/health/subsystems/{id}` | One subsystem record (`esp32:<device>`, `runtime_host`, …); `404` unknown |
| GET | `/health/events?limit=&subsystem=&device=&severity=&type=&since=` | Diagnostic journal slice, most recent first |
| GET | `/health/faults?lifecycle=` | Faults, default open lifecycles (detected/confirmed/active); pass `all` for history |
| GET | `/health/metrics/{sub_id}/{metric}?since=&limit=` | Bounded metric history points `{ts, metric, value, unit}` |
| GET | `/health/snapshot` | Full diagnostic snapshot — contract v1.0, redacted (no tokens/secrets); suitable for support + future MERLIN ingestion |
| GET | `/speech/status` | Speech engine snapshot: mode/modes, listening flag, `inhibited` + `inhibition_reason`, provider block (name, simulated, model_state, vosk_installed, queue, latency, counters), rules, last partial/final/match, transcript history, journal size |
| GET/POST | `/speech/config` | Read/update engine config (mode, provider, models_dir, grammar_activation, inhibit_* , settle_ms, cooldowns); POST validates via `validate_speech_config`, persists to `.speech.json`, returns `applied` (+ `errors`) |
| GET | `/speech/models` | `models` discovered under models_dir, `active_model`, provider name, `vosk_installed` |
| POST | `/speech/mode` | `{mode}` — one of disabled/monitor/armed/interaction/suspended; resets recognizer buffer, emits `speech.mode_changed`; `400` on unknown mode |
| GET | `/speech/rules` | Voice activation rules (validated dicts) |
| PUT | `/speech/rules` | `{rules: [...]}` — replace the whole rule set; `400` with `errors` on validation failure |
| POST | `/speech/rules` | `{rule: {...}}` — upsert one rule by id; `400` on validation failure |
| DELETE | `/speech/rules/{id}` | Remove a rule; `404` unknown |
| POST | `/speech/test` | `{text}` — dry-run every rule: `normalized`, `matched`, `would_activate`, per-rule `verdicts` (score, eligible, reason). Never launches an experience |
| POST | `/speech/control` | `{action: clear_transcript|clear_journal|reset}` — clear displays/journal or reset the recognizer buffer; `400` on unknown action |
| POST | `/speech/simulate` | Simulated provider only (`422 not_simulated` on real hardware): `{action: partial|final|text|failure, text?, confidence?, error?}` — scripted transcript/fault injection |
| GET | `/speech/journal?limit=` | Activation journal (max 500): `{id, ts, outcome, mode, rule_id, experience_id, normalized, score, confidence, reason?}` |
| POST | `/system/restart` | Soft restart: stop playback → INITIALIZING → DORMANT |
| GET | `/system/readiness` | Ordered component-init report — each component `ok\|degraded\|failed\|skipped` with critical/degraded_ok classification; `ready` = all critical components healthy. Optional hardware (ESP32, sensors, speech model) never blocks readiness |
| GET | `/system/lifecycle` | Boot journal: boot_id, uptime, `boot_count`, `last_exit` (`clean` vs unsupervised termination), heartbeat freshness, bounded boot history + `appliance` block (mode, units) |
| GET | `/network/status` | NetworkManager connectivity snapshot: `state`, `connected` (true/false/**null when unobservable**), device, IP, SSID, signal, `lost_at`, `offline_duration_s`, drop/transition counts, history |

## Experience step vocabulary

| Action | Params |
|---|---|
| `play_video` | `{asset_id}` |
| `play_audio` | `{asset_id}` |
| `loop_media` | `{asset_id, loop, loop_seconds?}` |
| `wait` | `{seconds}` |
| `set_volume` | `{volume}` |
| `set_state` | `{state}` (validated against transition rules) |
| `black` | — |
| `stop_sequence` | — |

## Playback lifecycle

`GET /status` and play responses carry a `playback` block driven by real
player events (libvlc) rather than simulated timing:

```json
{
  "playback": {
    "asset_id": "...", "asset_name": "awakening.mp4",
    "status": "active",
    "position_ms": 1234, "duration_ms": 5600,
    "percent_complete": 22.0, "loop": false,
    "started_at": 1734…, "last_error": null,
    "backend": "libvlc", "hw_accel": true
  }
}
```

`status` is one of `received, validated, starting, active, paused,
completed, stopped, failed`. Internal frames (dormant black frame on the
persistent surface) are never reported as playback. Rapid successive play
commands are serialized — each gets its own lifecycle.

## Animation lifecycle

Characters are described by **animation profiles** deployed via
`POST /characters/deploy`:

```json
{"character_id": "persophany",
 "transition": "direct_cut",
 "selection": {"idle": "weighted_random", "awakening": "sequential"},
 "library": {
   "awakening": [{"asset_id": "a3", "weight": 1, "repeat": 1}],
   "idle":      [{"asset_id": "a1", "weight": 3},
                 {"asset_id": "a2", "weight": 1}]},
 "lighting": {"AWAKENING": {"zone": "halo", "scene": "awaken_ramp"}}}
```

Categories: `dormant, awakening, idle, listening, thinking, speaking,
reaction, farewell, sleeping, ambient`. Selection modes (per category):
`sequential`, `random`, `weighted_random`. Missing categories follow
`shared.constants.ANIMATION_FALLBACKS` — a character works with an
incomplete library. Transition types: `direct_cut`, `matched_frame`,
`fade_black`, `crossfade` (reported `unsupported` on the single-surface
libvlc backend — no composition pipeline).

The default lifecycle maps to runtime states:
`DORMANT → AWAKENING → IDLE → LISTENING → THINKING → SPEAKING → IDLE
→ FAREWELL → DORMANT`.

## Runtime states

`INITIALIZING, DORMANT, AWAKENING, GREETING, IDLE, LISTENING,
ACKNOWLEDGING, THINKING, SPEAKING, REACTING, DEPARTING, MAINTENANCE, ERROR`

Transitions are enforced by the state machine (see
`shared/constants/TRANSITIONS`); `black`/`dormant` is always a legal
recovery target; `ERROR` is reachable from every state.

## Studio-side APIs

Studio exposes its own JSON API (used by the web UI, unauthenticated for
local development — see Security notes):

- `/api/status`, `/api/control/{awaken,greeting,presence,stop,black,volume,character,restart}`, `/api/events`, `/api/runtime-events`
- `/characters/api`, `/media/api`, `/experiences/api`, `/devices/api`
- Audio Lab: `/audio/api/status`, `/audio/api/mixer` (volume|mute|solo|
  stop|stop_all|ducking), `/audio/api/test`, `/audio/api/presets[/<id>]`
- Experience Lab: `/experiences/api/<id>/definition` (PUT),
  `/experiences/api/<id>/publish|launch|archive|rollback`,
  `/experiences/api/rehearse[/<sid>/<action>|/state|/log]`,
  `/experiences/api/monitor[/<action>]`
- Production Reports: `/experiences/<id>/report?type=storyboard|script|
  cuesheet&which=draft|published|auto&paper=letter|a4&layout=annotated|
  standard|compact` (printable page), `/experiences/api/<id>/report?
  which=` (the report model as JSON)
