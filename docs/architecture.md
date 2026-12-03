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
│    ├─ media_engine   (persistent fullscreen surface +    │
│    │                  libvlc|cvlc|null backends,         │
│    │                  event-driven lifecycle tracker)     │
│    ├─ display        (scaling math: fit/fill/stretch,    │
│    │                  offsets — pure, unit-tested)       │
│    ├─ animation_eng. (per-character profiles: categories, │
│    │                  selection modes, fallbacks, cues)  │
│    ├─ asset_manager  (atomic, checksum-verified store)   │
│    ├─ sequence_engine(cancellable experience executor)   │
│    ├─ event_manager  (ring buffer + file log)            │
│    ├─ screenshot     (grim/scrot/ffmpeg capture)         │
│    ├─ esp32          (pluggable coprocessor iface + sim) │
│    └─ diagnostics    (psutil + /proc + display probing)  │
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

## Display & playback (v0.2)

- **Persistent surface.** The libvlc backend keeps one fullscreen
  `media_player` alive for the runtime's lifetime. Clips swap media on that
  surface — no window recreation, no desktop exposure, no black flash.
  Dormancy is a looping black frame on the same surface (marked `internal`
  so it never appears in playback status or events).
- **Scaling.** `runtime/display.py` holds pure math — `compute_scale` and
  `cropped_size` for `fit`/`fill`/`stretch` plus scale-% and ±500px
  offsets. OS-level rotation is authoritative; the runtime never rotates
  media (no double rotation).
- **Lifecycle.** `PlaybackTracker` follows real libvlc events:
  `received → validated → starting → active → completed/stopped/failed`,
  with position/duration/percent polled from the player. Rapid play
  commands are serialized through a single in-flight tracker.
- **Animation engine.** Character profiles map runtime states → animation
  categories (`ANIMATION_LIFECYCLE`), pick assets via sequential /
  random / weighted-random selection, and fall back through
  `ANIMATION_FALLBACKS` when a category has no media — incomplete
  libraries degrade gracefully. `direct_cut`/`matched_frame` are the
  seamless transitions; `fade_black` inserts a deliberate gap; `crossfade`
  is reported unsupported (single surface, no compositor).
- **ESP32 boundary.** `runtime/esp32.py` is a pluggable interface with a
  simulator (`SimulatedEsp32`) implementing the full surface — two
  lighting zones (`glass_leds`, `halo`), inbound events, outbound lighting
  cues. Transport is intentionally deferred until firmware exists
  (UART/MQTT candidates documented); nothing hardware-specific is locked in.

## Experience orchestration (v0.4)

- **Definition model.** `shared/experience_contract.py` defines the
  versioned, serializable **Experience → Scenes → Cues** contract:
  lifecycle stages (`dormant`…`recovery`, plus `completed`/`aborted`/
  `faulted`), cue types (`media.*`, `lighting.*`, `audio.*`, `voice.*`,
  `physical.*`, `control.*`), trigger types (`immediate`, `offset_ms`,
  `on_cue`, `on_event`, `manual`), declarative conditions only (no
  executable code), a subsystem resource map, and `validate_definition`
  (unreachable scenes, bad refs, dependency cycles, resource conflicts).
- **Experience Director.** `runtime/experience_director.py` drives one
  active experience at a time via `tick()` on a monotonic (injectable)
  clock — no sleeps in handlers or the loop. It tracks presence
  (`absent/candidate/present/departing` with `confirm_ms`, debounce and
  `departure_delay_ms`), pumps scene cues as triggers satisfy, enforces
  resource ownership (display/lighting zones/audio), applies per-cue
  required-vs-optional failure policy, honors cooldown and
  `max_duration_s`, and rejects stale acknowledgments via execution and
  correlation IDs. Scene-jumping `control.*` cues transition without
  re-pumping; abort/estop always return subsystems to the safe state.
- **Subsystem adapters.** `runtime/subsystems.py` binds real capabilities
  at the Pi boundary — media→`MediaEngine`, lighting→ESP32 coprocessor
  `send()` aligned to `ESP32_COMMANDS`; audio/voice/physical ship as
  explicitly-labelled simulation stubs pending hardware.
- **Studio boundary.** Studio holds drafts + published definitions
  (`Experience.kind="directed"`, `version`, `published_definition`,
  `sync_state`); publish validates, versions and syncs to the runtime,
  which re-deploys persisted definitions at boot — Studio disconnect never
  stops an experience. `SimulatedRuntime` embeds a real Director with
  simulated subsystems, and `services/rehearsal.py` runs deterministic
  fake-clock rehearsal sessions that can never reach live hardware.
- **Legacy preserved.** The step-list `SequenceEngine`/`Experience`
  (`kind="sequence"`) is untouched; directed and sequence experiences
  coexist in the library.

## Audio subsystem (v0.5)

- **AudioEngine** (`runtime/audio_engine.py`) owns six logical buses —
  `master | character_voice | character_media | ambience |
  sound_effects | music` — independent of physical speaker topology.
  Effective level = `master × bus × duck × instance-gain` then an
  output ceiling (conservative defaults: master 60%, ceiling 90%).
- **Backends are pluggable.** `VlcAudioBackend` runs a libVLC
  `MediaPlayer` per concurrent instance (same dependency as the video
  pipeline; WAV/MP3/OGG/etc.; works on Pi 3 and Pi 5 via ALSA/VLC
  device selection). `SimAudioBackend` is deterministic and injectable-
  clock driven — used by tests, rehearsal and when no output exists;
  it is always labeled `simulated`.
- **Ducking** is policy-driven: trigger buses (default
  `character_voice`) or `dialogue`-flagged instances duck target buses
  by `amount_pct` with `attack_ms`/`release_ms` ramps stepped in
  `pump()` — no sleeps anywhere. Embedded video dialogue ducks via
  ref-counted `duck_hold`/`duck_release` taken by the media adapter
  when a cue carries `dialogue: true`. `character_media` bus level
  drives the video player's volume so embedded audio mixes with
  everything else.
- **Fades** are per-instance ramps (fade-in on play, `audio.fade`,
  `fade_out_ms` on stop). Concurrency is capped per bus
  (`BUS_CONCURRENCY`); overflow steals the lowest-priority instance or
  rejects lower-priority newcomers — queues can't grow unbounded.
- **Director integration.** `AudioSubsystem` maps `audio.*` cues onto
  the engine; cue→instance tracking feeds `adapter`-type completion;
  `audio_<bus>` resources serialize per-bus while independent buses run
  concurrently. Deploy-time `experience.audio_groups` register seeded-
  RNG random groups; `experience.audio_ducking` overrides the policy
  per experience. Safe state (`stop_all` + duck reset) is part of
  abort/estop/maintenance.
- **Studio.** Audio Lab (mixer, ducking config, sound designer,
  presets) talks to the same adapter surface on live and simulated
  devices; `MediaAsset` carries audio metadata (bus, gain, dialogue,
  sample rate, channels); `Character.acoustic_profile` is a data-driven
  JSON profile; `AudioPreset` is a reusable named bundle.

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
