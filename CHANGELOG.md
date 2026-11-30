# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [0.2.0] — 2026-12-21

Display engineering, playback orchestration and runtime maturity (Sprint 2).
Informed by physical Pi 3 commissioning on Raspberry Pi OS Trixie
(Wayland + XWayland, VLC 3.0.24, 600×1024 portrait).

### Added

- **Runtime — display management** (`runtime/display.py`, media engine rewrite):
  - Persistent fullscreen libvlc surface; no per-clip window recreation.
  - Scaling modes `fit` / `fill` / `stretch` plus character scale (50–150%)
    and ±500 px x/y offsets — pure-math `compute_scale`/`cropped_size` are
    unit-tested without hardware.
  - Reliable black states: dormant black frame on the persistent surface,
    Return to Black no longer exposes the desktop, graceful black fallback
    on playback errors / missing assets.
- **Runtime — playback lifecycle**: real libvlc event-driven status
  (starting → active → completed/stopped/failed), position/duration/percent
  reporting, loop flag, per-command playback ids, serialized rapid commands.
  Internal frames (e.g. black frame) are excluded from status and events.
- **Runtime — animation engine** (`runtime/animation_engine.py`): per-character
  animation profiles keyed by category (awakening/idle/listening/thinking/
  speaking/reaction/farewell/sleeping/ambient), sequential / random /
  weighted-random selection, looping with repeat limits, configurable
  transitions (cut, matched-frame, fade-through-black, crossfade where the
  backend supports it), fallbacks, interruptibility, lifecycle hooks that
  map animation categories to state-machine states; runs with incomplete
  animation libraries.
- **Runtime — maintenance mode**: `POST /system/maintenance` +
  `POST /system/resume` — releases the surface for desktop access, suspends
  automatic sequences and sensor wake; resume restores black + DORMANT.
- **Runtime — remote display preview**: `GET /display/screenshot` (PNG,
  authenticated); tries wayland-tools / grim / scrot / ffmpeg-x11grab and
  reports capture limitations honestly instead of misleading images
  (`X-Capture-Method`/`X-Capture-Warning` headers).
- **Runtime — display config**: `GET|POST /display/config` (scaling, offsets,
  scale %, hide-cursor, background) persisted to `config.yaml`; survives
  restarts. `GET /display/status` reports detected geometry/session.
- **Runtime — animation control**: `POST /animation/state` (lifecycle state
  for the active character), `POST /characters/deploy`,
  `GET /characters`, `DELETE /characters/{id}` for animation profiles.
- **Runtime — enhanced diagnostics**: `/diagnostics` now reports display
  probing (model, connector modes, session type, resolution), player backend
  + version, playback health, ESP32 status; unmeasured values are reported
  as `"unavailable"`/`"unsupported"`/`"simulated"` explicitly.
- **Runtime — ESP32 foundation** (`runtime/esp32.py`): pluggable coprocessor
  interface (`Esp32Interface`) + `SimulatedEsp32`; two lighting zones
  (`glass`, `halo`), lighting cue execution (scene/brightness/color/effects),
  simulated inbound events (presence, motion, light, button). Transport is
  intentionally replaceable — see docs.
- **Studio — display calibration UI** (`/devices/<id>/display`): detected
  resolution/orientation, scaling mode, scale %, px offsets, fullscreen,
  hide cursor, background color; live aspect-correct preview showing
  crop/fit; Apply/Save/Reset/Test/Revert; per-device persistence.
- **Studio — dashboard**: real playback status panel (asset, position,
  duration, %, backend); maintenance-mode banner + controls; remote
  screenshot preview with manual/optional auto refresh; ESP32 status/sim
  controls for simulated devices.
- **Studio — data model**: `devices.display_config`,
  `characters.animation_config` + `characters.lighting_cues`,
  `media_assets.codec/audio_codec/frame_rate/aspect_ratio`; ffprobe upload
  enrichment populates the new media fields.
- **Migration**: additive `studio/migrate_db.py` runs at startup — upgrades
  v0.1 databases in place; no clean install required.
- **Deployment**: systemd unit rewritten for Wayland/graphical-session
  (`graphical-session.target`, `DISPLAY`/`XDG_RUNTIME_DIR` env, restart
  policy); install.sh updated accordingly.
- **Tests**: +39 tests (95 total) — scaling math, display config validation,
  playback lifecycle + completion + errors, animation categories/lifecycle/
  missing-category fallback, maintenance mode, screenshot auth, ESP32 sim,
  lighting cues, in-place v0.1 DB migration, startup config.

### Changed

- `POST /playback/play` accepts optional `metadata` (character/category) and
  returns a `playback_id` for lifecycle correlation.
- `GET /status` now includes the `playback` block (asset id/name, character,
  status, position, duration, %, loop, started-at, last error, backend).
- `GET /capabilities` advertises `display`, `animation`, `screenshot`,
  `maintenance`, `esp32` feature flags.
- `config.example.yaml` gained `display:` and `esp32:` sections.
- Raspberry Pi service waits for the graphical session and exports the
  display environment instead of assuming X11.

### Backward compatibility

- All v0.1 endpoints, response shapes and the simulator surface are
  unchanged; the SQLite DB upgrades in place; seeded characters/devices
  untouched. No breaking changes.

### Known limitations

- Crossfade transitions are reported as `unsupported` by the libvlc backend
  (no composition pipeline); matched-frame/direct-cut are the recommended
  seamless path.
- Screenshots may not capture hardware-decoded video planes on Wayland —
  the endpoint reports `limited: true` + notes when capture is likely wrong.
- Physical Pi commissioning (persistent surface on Wayland, autostart,
  audio, thermal) is **not claimed verified** — see commissioning.md.

## [0.1.0] — 2026-11-30

Initial development release establishing the end-to-end Magic Mirror platform.

### Added

- Monorepo structure separating Studio, Runtime, shared contracts, character
  assets, deployment assets, tests and documentation.
- **Magic Mirror Studio** (Flask + SQLAlchemy + SQLite, Flask-Migrate):
  - Dark-themed responsive UI with persistent sidebar navigation and mobile
    navigation.
  - Dashboard: live/simulated runtime status, health metrics, manual controls
    (awaken, greeting, presence simulation, stop, black, volume, character
    select, restart).
  - Character Studio: full CRUD, duplicate, archive, portrait/reference-sheet
    upload, personality/backstory/voice/rendering configuration; seeded
    Persophany and ORION.
  - Media Library: drag-and-drop upload with progress, FFprobe inspection,
    preview, search/filter, categories, tags, checksums, transfer to device,
    remote play, delete with dependency validation.
  - Character Response Libraries: categorized response definitions decoupled
    from media assets, with media association.
  - Experience Designer: ordered-step sequence editor (play, wait, volume,
    state, loop, black, stop), validation, duplicate, deploy and remote
    execution.
  - Device Manager: multi-device registration, connection testing, live vs
    simulated devices, diagnostics view.
  - Diagnostics workspace: filterable, structured event log.
  - Settings workspace: basic configuration display and runtime defaults.
  - Mobile Remote: simplified touch-friendly control page at `/mobile`.
  - Placeholder workspaces for Behavior Engine, Conversation Lab and AI
    Services with documented future capabilities.
- **Magic Mirror Runtime** (standalone Flask service):
  - Versioned REST API v1 with bearer-token device authentication, request
    validation, correlation IDs and duplicate-command protection.
  - Explicit runtime state machine (INITIALIZING → … → ERROR) with transition
    rules, timeouts and graceful recovery.
  - Pluggable media backend abstraction: VLC (libvlc / cvlc) and a Null backend
    for headless development; maintains black dormant display.
  - Local asset store with checksum-verified atomic uploads.
  - Sequence engine executing deployed experiences off-main-thread.
  - System diagnostics (CPU, memory, temperature, storage, uptime) and
    structured event log.
  - Simulated sensor/presence events.
- **Shared contracts**: state names, media categories, asset types, API error
  codes and provider interface stubs for future AI services (STT, LLM, TTS,
  lip-sync, rendering, external capabilities).
- **Testing**: pytest suite covering CRUD, auth, state transitions, sequence
  validation/execution, checksum verification, upload security, storage
  abstraction, live/sim separation and an end-to-end simulated workflow.
- **Deployment assets**: Windows setup/run scripts, Raspberry Pi install
  script + systemd unit, Render-ready configuration notes.
- Documentation: architecture, API reference, Pi setup, commissioning
  checklist, roadmap.

### Security

- Bearer-authenticated runtime endpoints; no hardcoded production credentials.
- Upload filename sanitization, size limits, extension allow-list, directory
  traversal prevention and atomic replacement.
- Secrets excluded from source control; redaction of sensitive fields in logs.

### Known limitations

- Physical playback performance, audio routing, display orientation and
  autostart must be validated on real Raspberry Pi hardware.
- AI provider integrations are interface stubs only.
- Polling-based status updates; WebSocket transport deferred.
