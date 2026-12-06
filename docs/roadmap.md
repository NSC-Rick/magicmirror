# Development Roadmap

## v0.1.0 — Development bench (current)
Studio + Runtime foundation, media pipeline, experiences, simulated mode.

## v0.2 — Hardware hardening
- Validate playback/audio/autostart on the Pi 3 (see commissioning checklist)
- Tune backends (libvlc vs cvlc), portrait handling, black-frame behaviour
- Studio admin authentication (required before any exposure beyond LAN)

## v0.3 — Senses
- ESP32 peripheral bridge (MQTT or serial): PIR, LD2410 radar, light, distance
- Sensor → state machine event mapping in Behavior Engine (first functional
  version, replacing the placeholder)
- Configurable idle/attention behaviors per character

## v0.4 — Voice
- USB microphone capture + wake-word-free VAD gating
- Cloud STT provider integration (interface already defined)
- Response library v2: randomized/contextual/avoid-recent selection

## v0.5 — Conversation
- LLM provider integration, conversation history, persona prompts
- ElevenLabs TTS per-character voice
- Concurrent acknowledgment → think → speak pipeline per spec §21
- Response timeouts, cancellation, graceful local fallback

## v0.6.0 — System Health & Diagnostics (shipped)
- Runtime-owned SHDE: provider registry, threaded collection, health
  assessment, fault lifecycle + dedup, SQLite journal + metric history
- ESP32 as first active diagnostic provider (identity, connectivity,
  resources, sensors, lighting); runtime_host provider
- Studio System Health Center: overview, ESP32 detail, event console,
  redacted JSON snapshot export, MERLIN informational placeholder
- Firmware additive diagnostics: MAC, boot_count, last_cmd_ms,
  `/api/v1/sensors`
- Physical bench procedure: commissioning Tests A–H (pending hardware)

## v0.6.1 — Experience Designer (shipped)
- Visual cue authoring: action picker, human-readable cue cards,
  structured per-action editors — no JSON editing for normal work
- Asset browser + preview (specific-asset and category selection)
- Sequential/parallel choreography via triggers + adapter completion;
  read-only choreography overview per scene
- New shared validation: circular deps, display-surface conflicts,
  timeout-vs-duration, required-cue completion
- Deferred: drag-and-drop multitrack timeline (read-only overview
  shipped instead), live-runtime scene rehearsal

## v0.6.x — Diagnostics growth
- Health providers for audio engine, media engine, experience
  director, network, asset store (placeholder cards today)
- PIR/ToF sensor drivers feeding `/api/v1/sensors`
- MERLIN service consuming the versioned snapshot contract

## v0.7 — Dynamic rendering (experimental)
- Cloud lip-sync (Sync Labs / D-ID / HeyGen) behind provider interface
- Audio-reactive animation for ORION
- Optional local GPU rendering path

## Backlog — MERLIN (Studio Intelligence Assistant)

A future embedded AI assistant for Studio, conceptually modeled on Eric
in the Financial Modeler. **Not implemented in Sprint 5** — investigate
Eric's architecture for reusable components before any build.

Planned capabilities:

- Release-maintained application knowledge base (ingests structured
  capability/config contracts like the ones shipped in v0.4/v0.5).
- Context-aware Studio guidance and guided workflows.
- Read-only diagnostics and configuration analysis.
- Asset and experience readiness assessment.
- Collaborative experience authoring; natural-language generation of
  draft scenes, cues and lighting/audio effects.

Hard constraints (by design, not implementation detail): publishing,
live execution and physical hardware activation always require explicit
human approval; MERLIN is advisory/drafting only.

## v1.0 — Cloud operation
- Render-hosted Studio + PostgreSQL
- Outbound device channel (Pi initiates WebSocket/MQTT — no port forwarding)
- Multi-user admin, audit trail, cloud media storage backend
