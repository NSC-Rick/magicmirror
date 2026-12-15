# Run Report — Operator Guide

Every execution the mirror performs — a directed experience, a manual
video play, an audio test, a voice-activation attempt, a guest
interaction test, or a Studio rehearsal — produces one **Run Report**:
a single JSON diagnostic record you can view in Studio, export, and
hand to someone who has never touched the Pi.

The report answers: *what ran, with what effective configuration, what
did each subsystem decide and observe, and where did reality diverge
from intent* — without SSH-ing into the device.

## 1. Finding reports

**Studio → Run Reports** (`/reports/`).

- Filter by device, execution type, outcome, experience and date.
- Each row shows the short run id (`R0042`), type, outcome, warning
  count and the latest operator acceptance status.
- `simulated` rows come from a simulated device (rehearsals); hardware
  runs are the real thing. The badge never blurs the two.

Click a row for the detail page. Sections are progressively disclosed —
the summary and timeline are up front; the raw event journal, config
diff and environment snapshot are one click deeper.

## 2. Reading a report

| Section | What it tells you |
|---|---|
| Summary | run id, trigger (how it started), outcome, termination reason, duration, device, character, build (version + git commit — dirty flags shown) |
| Timeline | scene entry/exit, expected vs actual duration, per-cue eligible→dispatch→ack→complete timing |
| Decisions | every event the Director evaluated: which transitions were candidates, what each condition resolved to, which won and why the rest were rejected — including events that matched *nothing* |
| Media / AV | playback lifecycle (load, play, first frame mapped, end-hold, transitions) + the AV compensation actually applied; `item_transitions` records requested-vs-observed native item identity per replacement (`media.identity_mismatch` warns when they disagree >1.5 s) |
| Audio | per-instance bus/gain/underruns + mixer snapshot at finish |
| Interaction | arm→listening→speech→classify window: threshold, ambient level, peak levels, what the guest's audio looked like vs the gate; terminal outcomes carry `speech_evidence` (utterance starts / qualified / discarded / peak / total ms) so silence-with-blips and a completed-unmatched utterance stay distinguishable |
| Calibration | ambient calibration that ran inside the experience: measured vs previous ambient, effective threshold, sample quality (spread, contamination, suppressed ms), attempts/rejection reason, persistence outcome, speech-mode restore |
| Speech | transcript (per privacy mode), candidates with scores, selected category or the exact rejection reason. For group-bearing activation rules, each attempt's `data.group` records the sequence evidence: candidates, selected member, selection reason, encounter history and cooldown state |
| Configuration | the *effective* config at exec start — the overrides list shows YAML-vs-persisted discrepancies (e.g. av_sync 250 → 1500) |
| Environment | CPU/temp/memory/storage/USB/display/ALSA at exec start + min/max/avg resource samples during the run |
| Assets | resolved manifest for the deployed definition — each entry pins the exact content identity (`checksum_sha256`, `revision`) plus availability, so a stale deployed revision is provable from the report |
| Journal | every event in order — `execution` scope = owned by this run, `context` = ambient evidence in the ±30 s window, `context_foreign_exec` = context that provably belongs to a *different* execution (kept for ambient evidence, never merged into this run's structured fields) |
| Final state | what was still running/owned when the run closed — retained players, stuck sessions, pending callbacks; `clock` records wall-vs-monotonic divergence since process start (long-uptime AV-sync watch). An empty/absent snapshot reports `available: false` + a finding rather than masquerading as verified cleanup |
| Warnings | cross-check verdicts: dropped telemetry, persistence failures, missing scene data, retained resources |

## 3. Diagnosing the classic cases

**"The guest said yes and nothing happened."**
Detail → Decisions. Find the `interaction.classified` event. If it's
absent, go to Interaction/Speech: was speech detected at all? Was the
transcript matched (`speech.interaction.matched`) or rejected
(`unmatched` — the `reason` field says *ambiguous*, *below confidence*,
*inactive session*…)? If classified but no transition, the Decisions
row for that event shows every candidate and why each evaluated false —
a classification success vs a transition-condition failure is the
distinction this report exists to make.

**"Lip sync drifted."**
Media/AV shows the compensation actually applied; Configuration →
overrides shows whether the YAML value was superseded by a persisted
override. Resource summary shows whether CPU/thermal throttling
coincided. For **long-uptime** drift (audio progressively later after
hours of idle, cured by a restart), see the sink-queue evidence below.

**"Audio drifts late after hours of uptime."**
Audio → snapshot carries the sink-queue evidence gathered for the
long-uptime AV-sync investigation:

- `mixer.stats.pipe_queue_ms` — PCM bytes still queued in the aplay
  stdin pipe at the last write tick, expressed in ms of audio
  (kernel-measured via `FIONREAD` — never estimated; `null` where
  unsupported).
- `mixer.stats.pipe_queue_max_ms` / `alsa_delay_max_ms` — *lifetime*
  maxima since stream open.
- `audio.queue_max_ms_exec` / `audio.alsa_delay_max_ms_exec` —
  *this execution's* window maxima (the window is zeroed at record
  init; never subtract lifetime maxima to get a per-run figure).
- `mixer.output.stream_id` — session-unique serial from the mixer's
  lifetime open counter; a different id between reports means a
  reopen happened. `reopens` counts supervisor reopens,
  `manual_reopens` operator-initiated ones.
- `alsa_delay_ms` — kernel ALSA playback delay readback via
  `/proc/asound/.../status` (`null` where unavailable).
- `mixer.stats.silence_skips` — regulator interventions: idle
  silence frames withheld because the queue exceeded
  `sink_queue_cap_ms`.

Compare Media → `playback_count`, `idle_since_last_play_ms`,
`request_to_playing_ms` (play request → verified Playing; always a
small positive span — a negative value is a stale-stamp defect, not
a real interval) and AV → `attach_at_mono`, `armed_at_mono`,
`released_at_mono`, `attach_to_release_ms` (≈ clip duration by
design — a resource lifecycle span, NOT audio-start latency; that is
`arm_offset_ms`), `comp_ms` between a fresh and an aged run.

The **shipped correction** (`audio.sink_queue_cap_ms`, default 40 ms)
withholds generated idle silence while the queue exceeds the cap —
authored frames are always written. `queue_max_ms_exec` riding near
the cap + one frame with nonzero `silence_skips` is the healthy
corrected signature; `pipe_queue_max_ms` climbing for hours is the
pre-fix signature. Rollback: config `0` or `POST
/api/v1/audio/queue_cap {"ms": 0}`. The Studio Audio Lab **Reopen
Audio Output** button performs the idle-only operator reset without
SSH.

**"Did it recover cleanly?"**
Final state lists anything still owned at close. `status: interrupted`
means the runtime died mid-run and the partial was recovered — all
captured evidence is still in the record.

## 4. Adding operator observations

On a report's detail page, the observation form records what *you* saw
— expected vs observed behavior, actual guest response, lip-sync
assessment, visible artifacts, ambient conditions, acceptance
(not_reviewed / passed / failed / conditional) and free-text notes.

Observations are stored inside the record and are clearly separated
from runtime-measured evidence — the export shows both.

## 5. Exporting

Every report offers three exports from the same record:

- **JSON** — the authoritative diagnostic artifact. Contains the
  definition, effective config, full evidence and original event
  payloads. Send this for engineering analysis.
- **CSV** — the chronological event journal, for spreadsheets/diffing.
- **PDF** — the printable summary for production files.

`GET /api/reports/<id>/export.json|events.csv|report.pdf` on the
runtime works too — no manual log collection needed.

## 6. Correlating an external video

The report is complete without a recording, but a phone/OBS video of
the physical mirror is a natural complement:

1. Record the run externally. Note the filename.
2. On the report detail page, save the filename as the **recording
   reference** with any notes.
3. To align the video with the journal, use the report's **milestones**
   (elapsed_ms anchors): `experience started`, `first frame mapped`,
   `listening window open`, `guest speech detected`, `response
   classified`, `experience completed`. Each also carries a UTC
   timestamp, so a wall-clock-visible clock in frame gives an exact
   anchor.

Milestones are the deliberate correlation surface — no runtime video
capture exists or is planned for normal operation.

## 7. Privacy & retention

- Transcripts follow `reporting.transcript_mode`:
  `full` (default), `redacted` (length markers), `none` (stripped).
  Raw microphone audio is **never** recorded.
- Reports live in `<media_dir>/reports/` — bounded by
  `reporting.retention_reports` (200) and `reporting.max_storage_mb`
  (256); oldest runs evict automatically. Delete any report from its
  detail page or the API.
- If the runtime crashes mid-run, the partial is finalized on next boot
  as `interrupted` — you lose at most the last flush interval
  (2 s) of journal, never the whole record.

## 8. When the report isn't enough

Honest limits (full list in `docs/observability.md` §7):

- Software events prove a frame was *mapped* or PCM *submitted* — not
  that pixels lit or air moved. Physical anomalies still want the
  external video.
- Resource sampling runs every 5 s; sub-second stalls are the media
  executor's domain, not the report's.
- `incomplete` status + warnings tell you which evidence is missing —
  trust the flags, not the silence.
