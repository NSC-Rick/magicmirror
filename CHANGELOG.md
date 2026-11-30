# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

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
