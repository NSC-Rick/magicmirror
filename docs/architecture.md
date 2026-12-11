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

## Audio subsystem (v0.5 → unified mixer)

- **AudioEngine** (`runtime/audio_engine.py`) owns six logical buses —
  `master | character_voice | character_media | ambience |
  sound_effects | music` — independent of physical speaker topology.
  Effective level = `master × bus × duck × instance-gain` then an
  output ceiling (conservative defaults: master 60%, ceiling 90%).
  The engine is the single volume authority — the mixer only applies
  the gains the engine pushes.
- **Unified mixer backend** (`runtime/audio_mixer.py` +
  `MixerAudioBackend`, commissioned PoC A). ONE `aplay` child owns the
  resolved ALSA card for the process lifetime — every multi-client
  route (concurrent libVLC aouts, dmix) was proven silent on the
  commissioned hardware, so the retired `VlcAudioBackend`/dmix path
  does not exist as a live option. Each source decodes via ffmpeg →
  s16le/48 kHz stereo into a bounded prebuffered deque; a 20 ms NumPy
  frame loop applies per-source gain, sums, soft-limits the mix and
  writes the single output stream. Supervision reopens a dead `aplay`
  inside a bounded cooldown; `pcm_holders()` counts cross-process PCM
  owners (expected == 1).
- **Embedded media audio (PoC B2)** — `runtime/av_link.py` + video-only
  libVLC (`--no-audio` content players). When a clip with audio starts
  its vout, ffprobe-measured `start_time`/`duration` seed a predecoded
  `MixSource` on `character_media` that arms on the player's
  `State.Playing` event; `audio.av_sync_ms` (commissioned 250 ms on
  the reference Pi; `POST /audio/av_sync` recalibrates + persists)
  holds the video while audio catches the presentation point.
  Queued transitions early-arm the next source
  `media.transition_lead_ms` before the outgoing clip's video ends
  (PoC C TransSeq), keeping the tail dialogue alive across the seam.
- **SimAudioBackend** is deterministic and injectable-clock driven —
  used by tests, rehearsal and dev. On commissioned hardware a
  simulated fallback is ALWAYS readiness-degraded with an explicit
  `fallback_reason`; it never masquerades as production audio.
- **Ducking** is policy-driven: trigger buses (default
  `character_voice`) or `dialogue`-flagged instances duck target buses
  by `amount_pct` with `attack_ms`/`release_ms` ramps stepped in
  `pump()` — no sleeps anywhere. Embedded video dialogue ducks via
  ref-counted `duck_hold`/`duck_release` taken by the media adapter
  when a cue carries `dialogue: true`. `character_media` bus level
  becomes the MixSource gain in the mixer — same external semantics
  (Studio slider, presets, ducking) on the single-owner path.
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

## System Health & Diagnostics (v0.6)

- **Ownership**: the Runtime collects, assesses and persists health;
  Studio only visualizes. Monitoring continues with Studio closed;
  nothing depends on cloud services.
- **Contract** (`shared/diagnostics_contract.py`, versioned
  `"1.0"`): health classes HEALTHY/DEGRADED/FAULTED/OFFLINE/
  MAINTENANCE/UNKNOWN, integration status tracked separately from
  operational health, subsystem records (descriptor + connectivity +
  metrics with unit/validity/staleness + faults + capabilities +
  `data_source: live|simulated|unavailable`), fault codes +
  lifecycle (detected→confirmed→active→recovered→historical), event
  types, and a recursive `redact()` used by snapshot export.
- **Engine** (`runtime/health/engine.py`): a provider registry +
  threaded scheduler (default `interval_s` 10, `timeout_s` 4,
  `stale_after_s` 45, `confirm_collections` 2 — all under
  `config.health`). Each provider implements
  `descriptor()/collect()`; the engine fuses samples into contract
  records, tracks connectivity counters (latency, consecutive
  failures, losses, recoveries, last-loss/last-recovery), escalates
  failures DEGRADED→OFFLINE after the confirm window, marks last-
  known metrics **stale** rather than fabricating values, and emits
  journal events only on supported observations (connected,
  disconnected, recovered, timeout, firmware_incompatible,
  controller_restart, invalid_sensor_reading, sensor_recovery,
  configuration_error, lighting_command_failure).
- **Fault lifecycle** is deduplicated: a fault upserts
  `occurrences`/`last_seen` while open, flips to `recovered` on
  healing — transient blips can't spam the journal.
- **Persistence** (`runtime/health/store.py`): a small SQLite journal
  at `<media_dir>/health.db` (events, faults, metrics tables;
  bounded via `event_limit` + `metrics_retention_s`). Chosen over
  the in-memory EventManager because fault/metric history must
  survive Runtime restarts — documented rationale for the new layer.
- **Providers**: `Esp32Provider` (live HTTP via `esp32_devices`
  registry + `esp32.transport=http`, or `SimEsp32Client`; multi-
  controller via per-device subsystem ids `esp32:<id>`) and
  `RuntimeHostProvider` (reuses `runtime/diagnostics.py`). Missing
  firmware endpoints (e.g. `/api/v1/sensors` on old firmware)
  degrade to *unsupported capability*, never a fake-healthy metric.
- **API**: `/api/v1/health/*` under the existing bearer auth; the
  snapshot endpoint returns the whole health state with secrets
  redacted — designed as the future MERLIN ingestion surface.
- **Studio**: System Health Center (nav → System Health) is read-only
  monitoring + snapshot export; Device Manager remains the
  commissioning/config workspace. `SimulatedRuntime` embeds a real
  engine with sim providers so Studio exercises identical code paths
  — data is labeled `simulated` end to end.

## Speech Recognition & Voice Activation (v0.8)

- **Ownership**: all recognition, phrase matching and activation is
  Runtime-owned (`runtime/speech/`); Studio is configuration,
  commissioning and diagnostics only. Voice activation works with
  Studio closed and offline.
- **One microphone**: the engine never opens its own capture process.
  `AudioInputProvider.on_pcm` is a raw-PCM tap on the GIE's single
  `arecord` subprocess — the same 16 kHz/1ch/S16_LE frames that feed
  VAD are handed to the recognizer (`engine.feed_pcm` enqueues and
  returns; bounded ~50 ms frames, queue capped at `queue_frames`
  ≈ 3 s, oldest dropped first). A simulated mic feeds a simulated
  recognizer end to end.
- **Providers** (`runtime/speech/providers.py`):
  `SpeechRecognitionProvider` interface (`open/close/feed_pcm/reset/
  set_grammar` + `on_result`/`on_error` callbacks) accommodates
  Whisper later; `VoskProvider` (optional `vosk` dep, ARM64 wheels on
  Pi 5) runs Kaldi recognition on a `speech-vosk` worker thread so
  capture is never blocked, with constrained-grammar support while
  armed; `SimulatedSpeechProvider` takes scripted transcripts for
  tests and the Studio lab. `provider: auto` picks Vosk for physical
  mics, simulated for simulated ones; a missing vosk package or model
  reports unavailable — it never fails Runtime startup.
- **Modes** (`SPEECH_MODES`): disabled / monitor (transcribe-only
  diagnostics) / armed (activation rules live) / interaction
  (reserved for experience-scoped replies) / suspended. Transitions
  emit `speech.mode_changed` and reset the recognizer buffer.
- **Rules** (`runtime/speech/rules.py`): declarative JSON — id, name,
  primary + alternative phrases, match strategy (exact | contains |
  fuzzy difflib ≥ threshold), `confidence_min`, `cooldown_s`,
  `required_state` (runtime-state gate, e.g. dormant),
  `allow_partial` (default off — partials never fire),
  `scene_id`, `priority`, `experience_id`. Validation mirrors the
  interaction config contract — invalid rules never arm. The bundled
  "Santa Summoning" rule targets `onp-001` as data, not code.
- **Activation path**: a final transcript is normalized (NFKD fold,
  lowercase, punctuation/whitespace collapse), matched, then gated by
  eligibility — not inhibited, mode armed, required_state, confidence
  floor, cooldowns — before `speech.activation.matched` publishes and
  `director.start(experience_id, scene_id)` runs through the normal
  orchestration path. The Director's verdict lands in the activation
  journal (`activated` or `rejected: <director code>`); a global
  `activation_cooldown_s` plus per-rule `cooldown_s` prevent
  overlapping runs. No media is touched directly.
- **Self-trigger prevention**: recognition is inhibited while the
  mirror is talking — playback active, experience running, the
  `settle_ms` post-playback window (started by terminal media events
  or detected playback edges), maintenance state, or operator
  suspend — and `provider.reset()` discards buffered audio on every
  inhibition edge in both directions, so the character's own dialogue
  tail can't produce a delayed match. The active reason is reported
  in status/health (`inhibited`, `inhibition_reason`). No echo
  cancellation or full-duplex conversation — deferred.
- **Persistence**: config + rules persist to `<media_dir>/
  .speech.json` on every write, validated on load with fallback to
  the `config.yaml` `speech:` seed — the `.audio.json`/
  `.interaction.json` pattern.
- **Events**: `speech.started/ended`, `speech.recognition.partial/
  final/error`, `speech.activation.matched/rejected`,
  `speech.mode_changed`, `speech.inhibited/resumed` — published to
  the EventManager (`source: speech`) and relayed to the Director.
- **Health**: `SpeechHealthProvider` (subsystem `speech`) reports
  provider/model state, mic feed, queue depth, latency, counters and
  the inhibition reason; simulated is labeled simulated end to end
  (HEALTHY + pending), missing vosk/model reports OFFLINE +
  not_configured — never compromises playback or other services.
- **Studio**: the Interaction Lab gains a Voice Recognition section —
  mode chips, live transcript (partial/final/confidence/latency),
  activation rules editor, Test match dry-run (verdicts with
  per-rule scores and eligibility reasons), and the activation
  journal. `SimulatedRuntime` embeds the real engine with simulated
  providers.
- **Deployment**: `deployment/raspberry-pi/install-vosk.sh` installs
  the vosk wheel and provisions a small English model under
  `$MM_HOME/models` — the only networked step; recognition is fully
  offline afterward. `scripts/speech_diag.py` is a standalone
  arecord→vosk chain check used for commissioning.

## Operational Resilience & Appliance Mode (v0.9)

The v0.9 sprint turns the Runtime into a self-starting, self-recovering
appliance that owes nothing to Studio, an SSH session or the network.

- **Lifecycle journal** (`runtime/lifecycle.py`): every boot appends a
  record to `<media_dir>/.lifecycle.json` — boot id, timestamps, pid,
  version, cumulative `boot_count` and the *previous* run's exit
  (clean vs missing marker = unsupervised termination). A
  `.runtime-heartbeat` file's mtime refreshes every ~15s; staleness
  detects a hung/zombie process. A `.runtime.pid` lock enforces single
  instance before any subsystem starts.
- **Component readiness** (`runtime/readiness.py`): init is recorded
  in order — display, media, audio, assets, director, devices,
  interaction, speech, health, api — each `ok|degraded|failed|
  skipped` against a critical/degraded_ok classification. `ready`
  requires every *critical* component; a missing ESP32, sensor or
  speech model degrades, never blocks.
- **Network monitor** (`runtime/network.py`): polls NetworkManager
  (`nmcli`) — state, device, IP, SSID, signal, outage tracking and a
  bounded transition history. Observational only: NM owns
  reconnection, the monitor never runs competing reconnect loops.
  Crucially, an absent/failed `nmcli` reports `connected=null`
  (unknown) — never a false OFFLINE.
- **systemd supervision**: `magicmirror-runtime.service` is ordered
  after `graphical.target`/`display-manager.service`, exports the
  Wayland env, uses the explicit venv interpreter, restarts on failure
  (`RestartSec=5`, `StartLimitBurst` crash-loop protection), and
  hardens (`NoNewPrivileges`, `ProtectSystem=full`, graceful
  `TimeoutStopSec`). `magicmirror-black.service` is the **independent
  black guard**: a second, minimal unit (`scripts/black_guard.sh`)
  holding a static black surface so a Runtime crash cannot expose the
  desktop inside the restart window — no playback, no window
  ownership, no race with the media surface.
- **Appliance mode** (`runtime/appliance.py` +
  `deployment/raspberry-pi/appliance.sh`): persisted development ↔
  appliance switching. `enable` turns on both units; `dev` releases
  the black guard for desktop commissioning.
- **API**: `/api/v1/system/readiness`, `/api/v1/system/lifecycle`,
  `/api/v1/network/status` — Studio Health Center reads the same
  payloads.
- **SHDE**: three new providers — `runtime_lifecycle` (uptime, boot
  count, last exit, heartbeat), `network` (state/IP/signal/offline
  duration; OFFLINE fault only on *observed* loss), `display`
  (geometry drift vs configured orientation → re-probe recovery).
  Resilience events (`runtime_boot`, `network_offline`, …) flow into
  the diag journal like any other fault event.

The appliance-readiness milestone extends this with commissioned-state
persistence and autonomous recovery:

- **Stable hardware ids** (`runtime/hw_ids.py`): ALSA card numbers are
  transient (USB enumeration order races at boot); card names are
  stable. Commissioned mic/speaker specs persist as
  `plughw:CARD=<name>,DEV=<d>`; bare `hw:N` specs resolve through the
  card name at open. `wait_for_device` gives delayed USB enumeration a
  bounded grace window.
- **Two display layers, kept separate** (`runtime/display_commission.py`
  + `scripts/display_commission.sh`): `.display-os.json` is the
  compositor record (wlr-randr/xrandr transform, output, native mode)
  — applied by the unit's `ExecStartPre` and persisted into the
  labwc autostart so an OS reboot restores rotation before Runtime
  launches; `.display.json` remains the media-transform record
  (scale/crop/offsets) applied inside MediaEngine. Runtime verifies
  intended-vs-actual at boot and surfaces mismatches through the
  display health card.
- **Network watchdog** (`scripts/net_watchdog.sh` +
  `magicmirror-netwatch.service`): OS-level recovery independent of
  Runtime — NM-autoconnect grace, then bounded escalation (profile
  reconnect → radio power-cycle → networking restart), never a
  reboot, never aggressive loops, never credential access. Persistent
  state (`netwatch.json`) is surfaced read-only by the runtime
  network provider — Runtime observes, the OS acts.
- **Audio commissioning**: the mixer resolves its output spec through
  `hw_ids` with a USB-enumeration grace; an absent device degrades
  readiness with `audio_output_missing` rather than crashing — and a
  simulated fallback on commissioned hardware is degraded WITH the
  `fallback_reason`, never presented as operational audio. Mixer
  state (`master/buses/ducking/av_sync_ms`) persists in `.audio.json`;
  the single volume-writer rule is unchanged.
- **Graceful shutdown**: SIGTERM/systemd-stop marks the lifecycle
  journal then runs a bounded `ctx.shutdown()` — cues safe-state,
  ffmpeg/aplay children killed and reaped, video surface + players
  released, arecord stopped — inside `TimeoutStopSec=15`. A restart
  never inherits an orphaned PCM holder or zombie decoder.
- **Experience readiness**: boot records an `experiences` component —
  every published definition in `.experiences.json` re-arms through
  `director.deploy()` and missing asset_ids degrade honestly. The
  mirror boots to dormant black; nothing auto-plays.
- **Consolidated diagnostics** (`scripts/appliance_diag.sh`): one
  command exports units, lifecycle, API snapshots, display/audio/mic
  commissioning, nmcli, netwatch, experiences and bounded journals to
  `$MM_HOME/diag-<ts>.txt` — field support without shell archaeology.
  `appliance.sh` gains `diag` and manages all three units.

## Production Reports (v0.9)

Printable creative and technical documents generated **in Studio**
from the experience definition — Runtime is never queried or
interrupted.

- **Pure builder** (`shared/production_report.py`): composes the
  report model — enriched scenes (numbering, creative metadata, cue
  rows, script blocks, thumbnail selection, transitions, timeout
  destinations resolved with the same `abort|departure|next|scene:<id>`
  semantics the Director executes) plus the loop-safe, BFS-layered
  flow graph (entry → sequential/event/conditional/cue/branch/random/
  timeout edges → COMPLETED/ABORTED terminals).
- **Creative metadata**: optional scene keys (`synopsis`, `intent`,
  `dialogue`, `character`, `location`, `production_notes`,
  `thumb_ts`) and cue params (`line`, `alt_lines`, `prompt`,
  `expects`, `fallback_line`) — plain JSON that passes through the
  draft → publish → package pipeline untouched. Missing script text
  renders a "not recorded" marker; reports never invent dialogue.
- **Three report types + flow**: Creative Storyboard (per-scene panel
  with representative frame, direction summary and ruled annotation
  lines), Script & Dialogue (continuous script — speech vs stage
  direction typographically distinct, guest-listen prompts, expected
  responses, fallback dialogue, branch paths), Technical Cue Sheet
  (cue id/type/trigger, asset name+version, durations, buses/zones,
  required/on-failure, transition rows, missing-asset warnings).
- **Thumbnails without ffmpeg**: the printable page grabs frames
  browser-side (`<video>`+canvas at `thumb_ts`, default ~30%) so a
  Studio host with no ffmpeg still gets real panels; deployed-only or
  library-missing assets show an explicit placeholder — media is never
  transferred for reporting. A per-panel frame scrubber saves
  `thumb_ts` back to the draft as an explicit user action.
- **Print**: dedicated `report.html` — `@page` US Letter/A4 switch,
  ink-friendly grayscale, `break-inside:avoid` panel integrity, fixed
  footer (name · status v · date), compact vs annotation layouts,
  browser Print → Save as PDF.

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
