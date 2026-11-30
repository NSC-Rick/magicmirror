# Magic Mirror — Architecture

## Overview

```text
┌─────────────────────────────────────────────────────────┐
│  Magic Mirror Studio (Windows dev PC / future: cloud)    │
│  Flask + SQLAlchemy + SQLite/PostgreSQL                  │
│                                                          │
│  UI ── routes ── services ──┬─ storage (local → s3 later) │
│                             ├─ device_client (live HTTP)  │
│                             ├─ simulator (in-memory)      │
│                             └─ adapter (picks channel)    │
└──────────────────────────────┬───────────────────────────┘
                               │ authenticated REST /api/v1
                               ▼
┌─────────────────────────────────────────────────────────┐
│  Magic Mirror Runtime (Raspberry Pi)                     │
│  Flask API ── RuntimeContext                             │
│    ├─ state_machine  (explicit, validated transitions)   │
│    ├─ media_engine   (libvlc | cvlc | null backends)     │
│    ├─ asset_manager  (atomic, checksum-verified store)   │
│    ├─ sequence_engine(cancellable experience executor)   │
│    ├─ event_manager  (ring buffer + file log)            │
│    └─ diagnostics    (psutil / /proc)                    │
└─────────────────────────────────────────────────────────┘
```

## Design principles

1. **Prerecorded first.** Characters answer from local media libraries;
   dynamic generation is layered on later, never required.
2. **Character stays visibly engaged.** Acknowledgment and thinking media
   bridge cloud processing latency (see §21 of the spec).
3. **Shared contracts.** States, categories, actions and error codes live in
   `shared/constants` — Studio and Runtime can never drift.
4. **Adapter-seamed communication.** `services/adapter.py` picks a channel
   per device (live LAN client today; outbound cloud tunnel later). The
   simulated runtime implements the identical method surface.
5. **Runtime autonomy.** The Pi runs standalone; Studio is optional at
   runtime and only needed for administration and content deployment.

## Communication modes

| Mode | Adapter | Used for |
|---|---|---|
| `live` | `RuntimeClient` (requests → REST v1, bearer auth) | Real Pi on LAN |
| `simulated` | `SimulatedRuntime` (in-memory, same surface) | Dev bench, CI |

Simulated data is always flagged `simulated: true` and labelled in the UI —
it is never presented as hardware telemetry.

## Media pipeline

1. Upload → sanitized filename → temp stream → atomic store → SHA-256 →
   FFprobe enrichment (optional, non-blocking).
2. Transfer → device `/assets/upload` → temp file → checksum verify →
   atomic rename into runtime media dir → index update.
3. Play → `asset_id` resolved on-device → media backend → state machine
   updated; acknowledgments returned end-to-end.

## State machine

Defined in `shared/constants` — 13 states with explicit transition rules.
`ERROR` is reachable from every state; `DORMANT` is always a legal recovery
target. Per-state timeouts (config) drive auto-departure from IDLE, etc.

## Provider architecture (future)

`shared/protocols` defines abstract providers: speech recognition,
conversational intelligence, TTS, lip-sync, rendering, external capability.
Characters carry `rendering_mode` (prerecorded | audio_reactive |
cloud_lipsync | local_lipsync | procedural) so strategies are per-character
and provider-agnostic.

## Cloud readiness

- All Studio config is env-driven (`DATABASE_URL`, `STORAGE_BACKEND`, …).
- SQLite today; SQLAlchemy models are PostgreSQL-safe.
- No hardcoded localhost — device URLs come from the Device table.
- Render blueprint in `deployment/cloud/` (not deployed in v0.1).
- Remote Pi access will use an outbound-initiated channel (WebSocket/MQTT)
  — the Pi never needs a public address or port forwarding.
