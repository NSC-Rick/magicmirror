# Execution Observability & Diagnostics — v0.10.0

Design reference for the Run Report execution record: what is captured,
where the evidence comes from, what cannot be measured, and the rules the
instrumentation obeys.

Companion documents:

- `docs/run-report-guide.md` — operator guide + external video correlation.
- `docs/schema/run-report.schema.json` — normative JSON Schema (v1.0).
- `docs/capabilities/v0.10-observability.yaml` — capability contract.

## 1. Architecture

```text
producer threads ──► EventManager.log() ──► ring buffer + file log
        │                    │
        │                    └─► listeners[] (post-lock, non-blocking)
        │                           │
        │                           ▼
        │                  ExecutionRecorder (runtime/reporting.py)
        │                    ├─ open executions (correlation matchers)
        │                    ├─ per-exec event journal (bounded)
        │                    ├─ incremental scene/cue/decision/
        │                    │    media/audio/interaction/speech state
        │                    ├─ resource sampler (coarse cadence)
        │                    └─ writer thread → ReportStore
        │                           │
        │                           ▼
        │                <media_dir>/reports/
        │                     <exec>.open.json   (in-progress, atomic)
        │                     <exec>.json        (finalized)
        │                     index.json         (bounded summary list)
        │
        └─► enrichment edits (additive payloads only):
             director   — trigger, scene/cue timing, transition evals
             media      — all applied lifecycle events → event log
             av_link    — attach/arm/hold/transition/release events
             interaction— thresholds, levels, window timings
             speech     — session grammar, classification candidates
```

Everything below derives from **one authoritative JSON record** per
execution. Studio views, the printable report, the PDF and the CSV are
renderings of that record — no parallel evidence pipeline exists.

## 2. Evidence coverage matrix

| Requirement (spec §) | Evidence source | Status |
|---|---|---|
| Execution identity & provenance (§5) | Director `experience_started` + RuntimeContext build info (version, git commit/dirty probed once at boot) | implemented |
| Effective config snapshot (§6) | `config.to_safe_dict()` + `config._yaml_raw` + persisted `.audio/.interaction/.speech/.display.json`; **runtime-applied overlay** — engine `_cfg` (interaction/speech), mixer master/media-effective volume, `av_sync_ms` — wins over the file view; `discrepancies[]` records config_view vs applied, `overrides[].source` marks `runtime_applied`; `interaction_readback` carries provider threshold/ambient/sensitivity | implemented |
| Hardware/ops environment (§7) | `diagnostics.collect()`, `probe_display()` (cached ≤120 s), `hw_ids` ALSA lists, `/sys/bus/usb` enumeration, health snapshot, readiness, network monitor | implemented |
| Bounded resource samples (§7) | recorder sampler thread — psutil/thermal only, cadence `sample_interval_s` (default 5 s) | implemented |
| Experience definition snapshot (§8) | deployed definition embedded verbatim + `definition_hash` (sha256 canonical) + asset manifest resolved via `runtime.assets` | implemented |
| Director decision trace (§9) | enriched `scene_entered/completed/transition` payloads + `transition_evaluated` events (candidates, condition results, selected/rejected, ctx values) + `event_rejected` (stale/dup) | implemented |
| Cue execution diagnostics (§10) | `cue_started/cue_completed/cue_failed` carry eligible/dispatch/ack/complete monotonic stamps, completion policy, attempts, resource | implemented |
| Media lifecycle + AV sync (§11) | all verified `_drain` events logged (`media.first_frame`, `media.item_advance`, `media.paused`, `media.duration_known`, `media.loop_boundary`, `media.identity_mismatch`, `playback_*`) carrying `exec_id`/`gen`/`item_index`/`loop_iterations`/`playback_mode`/`player_session`/`vout_mapped` + `media.av_*` milestones + `AvLink.snapshot()` at start/end; `media.item_transitions[]` derives requested-vs-observed item identity per replacement — advisory Playing/labels are never proof of native item ownership | implemented |
| Guest interaction (§12) | existing `interaction.*` lifecycle + added ambient/threshold/peak/wait fields + session `speech_evidence` (starts/qualified/discarded/peak/total_ms) distinguishing incidental acoustic activity from qualified speech + `interaction.unmatched_utterance` evidence events | implemented |
| Speech recognition (§13) | existing `speech.*` journal + added session grammar/spec + per-candidate scores; `speech.interaction.session_ended` carries `exec_id` so post-close reconciliation fills `ended_ms`/`restored_mode` | implemented |
| Unified chronological journal (§14) | EventManager listener feed; `seq` + `t_mono` + UTC per entry; `scope` = execution\|context; ±context_s window | implemented |
| Final state reconciliation (§15) | post-finish subsystem snapshots + findings rules; `final_state` = at-termination truth, `final_state_verified` = second snapshot after `verify_delay_s` (1.5 s) with `cleanup.resolved`/`persistent`/`new` reconciliation | implemented |
| History vs current evidence | cumulative mixer counters are exec-attributed via `audio.mixer_stats_start`/`_end`/`_delta`; `mixer.history` remains the persistent log; resource samples only append to open records | implemented |
| Sink-queue backlog evidence (long-uptime AV sync) | `pipe_queue_ms` per-write FIONREAD occupancy + `alsa_delay_ms` procfs readback + exec-window maxima (`*_win`, zeroed at record init → `audio.queue_max_ms_exec`/`alsa_delay_max_ms_exec`) + stream identity (`stream_id`, `open_count`, `uptime_s`, `reopens`) + `request_to_playing_ms`, `playback_count`, `idle_since_last_play_ms`, av_link `attach_at_mono`/`released_at_mono`/`attach_to_release_ms` | implemented (observational; `null` off-Linux) |
| Subsystem isolation (P1B) | `POST /audio/output/reopen` — controlled aplay teardown while the player stays up (idle-only, `manual_reopens` counted separately from supervisor `reopens`); `GET/POST /audio/queue_cap` — bounded-queue regulator suppressing *generated idle silence only* (shipped default 40 ms, `audio.sink_queue_cap_ms`; 0 = off = rollback); both logged as events | implemented (regulator is production; reopen is an operator lever) |
| Execution ownership | `exec_id` threads Director→subsystem→media engine→embedded audio (`AudioInstance.embedded` + `exec_id`); internal cues never open standalone `manual_playback`/`audio_playback` records; duplicate advisory `playback_started` events fold into the single open playback record | implemented |
| Operator observations (§16) | `POST /reports/<id>/observations` — stored inside the record, acceptance statuses | implemented |
| Video correlation (§17) | `recording` block (reference/notes) + chronological milestones; no runtime video | implemented (fields) |
| Studio interface (§18) | `/reports` blueprint: history, filters, detail, observations, exports | implemented |
| Exports (§19) | JSON (authoritative, runtime + Studio), CSV event export, printable HTML + PDF (shared/report_pdf.py, zero deps) | implemented |
| Persistence & recovery (§20) | `.open.json` atomic partials, boot-time recovery → interrupted, retention bounds, delete API | implemented |
| First-frame / audible-sound truth | `vout_mapped` distinguishes *mapped frame*; nothing claims physical display/sound — measured vs estimated flagged | limitation: physical presentation is never proven by software events |
| USB device enumeration | `/sys/bus/usb/devices` walk — no lsusb dependency | implemented, unavailable on Windows dev (reported null) |
| Recognition queue depth / dropped frames | speech provider counters already in `speech.status()` | existing |
| Wall-clock ↔ monotonic skew | each event carries both `timestamp` (UTC) and `t_mono`; `elapsed_ms` computed from exec `t0_mono` | implemented |

## 3. Timing model

- Every journal event carries: `seq` (global append order), `timestamp`
  (UTC ISO), `t_mono` (`time.monotonic()`).
- `elapsed_ms` on report events = `t_mono − execution.t0_mono`.
- Sub-second scene/cue intervals use monotonic stamps; wall clock is
  display/correlation only.
- VLC `time`/`length` callbacks are evidence writes, not lifecycle
  verdicts — `time` is **not** journaled (per-frame volume); `length`,
  `vout`, `next_item`, `paused` are.

### Clock domains (long-uptime AV-sync investigation)

The Mirror has *five* potentially-independent clocks: `CLOCK_MONOTONIC`
(app pacing + all `*_mono` stamps), `CLOCK_REALTIME` (UTC display),
the ALSA hardware sample clock (drains the aplay buffer at the codec
rate), the video presentation clock (vout scheduling), and VLC's
internal input clock. The mixer write loop is paced by monotonic —
**not** by the sink. If app pacing and the hardware sample clock
disagree, the difference accumulates as queued PCM in the pipe+ALSA
buffers: audio arrives at the speaker progressively later while
`late_writes` stays zero (the app is never *behind its own* clock).
**Confirmed by physical isolation (R0115–R0117)**: ~54 ppm divergence
→ ~1,040 ms queued after ~5.4 h idle; `POST /audio/output/reopen`
restored sync with the player untouched. The shipped correction
(`audio.sink_queue_cap_ms`, default 40) withholds GENERATED idle
silence — ticks with no contributing source — while the queue
exceeds the cap; authored frames are always written.
`wall_minus_mono_ms` catches NTP steps/suspend but cannot measure
drift inside CLOCK_MONOTONIC itself vs the hardware clocks — that gap
is why the queue readbacks matter.

### Speech latency semantics

`latency_ms` on a Vosk `final` result measures **first queued audio
chunk → final result emitted** — it is *not* processing time. It
contains the spoken duration, Vosk's endpointing silence wait, and
queue/worker lag. A 7–10 s reported latency typically means the
utterance plus Vosk's endpointing wait took that long, not that a
short phrase took 8 s to decode.

Decomposed fields on `speech.recognition.final` (and carried into
`interaction.classified` `data.timing`):

- `first_partial_ms` — audio start → first partial (recognizer
  warm-up + intake lag).
- `speech_dur_ms` — last word's `end` offset (SetWords) — the
  utterance's own duration.
- `endpointing_ms` — `latency_ms − speech_dur_ms` — the post-speech
  wait Vosk imposed plus residual processing. Long conversational
  pauses live here; tune via `speech.endpointer`
  (short|medium|long|verylong; unset keeps the Vosk default).

Perceived guest→response latency = `interaction.speech_ended` (or
`interaction.classified`) → `playback_started` `elapsed_ms` delta in
the same run report journal — both carry `t_mono`.

## 4. Correlation strategy

- `data.exec_id` (director, interaction session, audio instance,
  speech session) — primary key.
- `correlation_id` (director exec corr, cue corr `exec_corr:cue_id`) —
  secondary.
- Manual/non-directed executions use scoped matchers:
  playback events → open `manual_playback`; audio `instance` →
  `audio_playback`; interaction `session` → `interaction_test`.
- Events inside an open execution window that carry no matching
  correlation land in the journal with `scope: "context"` (never
  claimed as execution-owned). Pre/post `context_s` (default 30 s)
  window attaches ambient evidence.

## 5. Persistence & durability

- `<exec_id>.open.json`: whole-record snapshot rewritten atomically
  (tmp+replace) by a daemon writer thread — never on a producer thread.
  Flush ≤ every `flush_interval_s` (2 s) per dirty record.
- On terminal event: final write `<exec_id>.json`, `.open` removed,
  `index.json` summary appended (bounded 500).
- Boot recovery: orphan `*.open.json` → finalized `outcome:
  interrupted`, `status: recovered`, preserving all captured evidence.
- Retention: `retention_reports` (200) count cap + `max_storage_mb`
  (256) size cap; oldest finalized evicted on finalize.
- `persistence_error` is recorded into `telemetry` — disk loss never
  raises into runtime paths; the in-memory record remains servable.

## 6. Performance budget & guardrails

- Listener work per event: O(1) dict appends; no I/O, no locks beyond a
  short deque append. Producer threads (media drain, audio pump, mic
  capture, director ingest) only call `EventManager.log` — the recorder
  never holds director/audio/interaction locks.
- Sampling: `sample_interval_s` ≥ 1 s, psutil cached interval + sysfs
  thermal reads only — no subprocesses in the sampler.
- Environment probing (`wlr-randr`, `aplay -l`, ffmpeg version, USB)
  runs at exec **start** on the request thread and is cached
  `environment_cache_s` (default 120 s).
- Per-exec journal cap `max_events_per_exec` (5000) → overflow counted
  in `telemetry.events_dropped`.
- `transcript_mode`: `full` | `redacted` | `none` controls transcript
  text retention in the record (audio is never captured).
- Disabled via `reporting.enabled: false` — a no-op listener; runtime
  behavior unchanged.

Measured overhead (dev host, 2000-event burst, one open execution):
`EventManager.log()` costs ~20 µs/event with the recorder listener
attached vs ~14 µs bare — **~6 µs/event incremental**, all O(1) dict
work on the calling thread. At the busiest realistic rate (~100
events/s including VLC lifecycle chatter) that is ~0.6 ms/s of added
work — under 0.1% CPU. The Pi 5 commissioning gate (spec §24.9) should
re-measure under a real playback load.

## 7. Known limitations

- **Physical truth**: software events prove a frame was mapped to the
  vout or PCM was submitted — not that the display lit or the speaker
  sounded. External video is the physical witness (§17).
- **Ack vs observable start**: `cue.dispatched_at` is the synchronous
  subsystem ack; actual observable start comes from media/audio events
  and may lag. Both are reported distinctly.
- **Resource sampling**: 5 s cadence cannot see <5 s stalls; the media
  executor's own stall detection remains the authority there.
- **Events pre-dating recorder attach**: the pre-context window uses the
  EventManager ring, which caps at 1000 entries — a very noisy boot can
  truncate the context window; `telemetry.context_truncated` flags it.
- **Rehearsal clock**: rehearsal records use the injected clock for
  elapsed time; `t_mono` fields there are sim-clock seconds.

## 8. Diagnostic methodology — lessons from the AV-sync investigation

The long-uptime audio backlog (R0109–R0160) is the reference case for
how Mirror defects should be run down. The sequence that worked:

1. **Observe a reproducible physical problem.** "Audio drifts late
   after hours; restart fixes it" — captured as correlated Run Report
   telemetry (arm-offset means on the same asset: fresh 307.7 ms vs
   aged 174.6 ms, non-overlapping) before any code was touched.
2. **Capture diagnostic evidence.** Instrumented the pipeline
   observationally first (`pipe_queue_ms`, `alsa_delay_ms`, stream
   identity, exec-window maxima) — a diagnostic build, not a
   speculative rewrite.
3. **Form a testable hypothesis.** App-clock production vs
   hardware-clock consumption → unbounded pipe backlog. Predicted
   rising queue on the same `stream_id` with zero underruns.
4. **Isolate the suspected mechanism.** `POST /audio/output/reopen`
   cleared the backlog with the player and runtime untouched —
   proving the backlog lived in the output stream, not elsewhere.
   One intervention, one variable.
5. **Implement the smallest justified correction.** The
   generated-silence-only watermark — no timing constants tuned to
   mask symptoms, no scheduled restarts, authored frames untouchable.
6. **Validate under physical operating conditions.** Automated suite
   for mechanism correctness; lip-sync acceptance stayed a human
   judgment at real checkpoints.
7. **Monitor over extended uptime.** 24 h 47 m soak with per-checkpoint
   reports; `silence_skips` counter proved the regulator was actually
   exercising, not just inert.
8. **Establish a verified acceptance baseline.** Tagged commit, honest
   limitations recorded (continuous-playback coverage, `git_dirty`
   caveat) rather than implied.

Two transferable rules:

- **Never subtract cumulative counters to fake a per-run figure** —
  exec windows are zeroed at record init; lifetime maxima stay
  separate (P2b/P1C lineage).
- **Honest null beats fabricated precision** — unavailable probes
  report null, advisory player events are never labeled physical
  presentation, and simulated backends label every value simulated.
