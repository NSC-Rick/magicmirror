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
| POST | `/playback/play` | `{asset_id}` or `{path}` (media-dir only), `loop`, `media_type` |
| POST | `/playback/stop` | Stop current playback |
| POST | `/playback/black` | Stop, show black frame, force DORMANT |
| POST | `/playback/volume` | `{volume: 0-100}` |
| POST | `/character/select` | `{character_id}` |
| POST | `/experiences/deploy` | `{experience: {id, name, steps:[...]}}` — persisted |
| POST | `/experiences/execute` | `{experience_id}` or inline `{experience}`; `409 runtime_busy` if running |
| POST | `/experiences/stop` | Cancel running sequence |
| POST | `/events/simulate` | `{event, params}` — e.g. `presence`, `presence_lost` |
| POST | `/system/restart` | Soft restart: stop playback → INITIALIZING → DORMANT |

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
