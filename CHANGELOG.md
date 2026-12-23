# Changelog

All notable changes to this project are documented here.
Format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

### Fixed — Studio device selection consistency

Device selection is now resolved centrally by `selected_device()`:
explicit `device_id` → persisted `mm_device` cookie →
`default_device()`. Previously the dashboard selector only set a
client-side variable while every page render and several proxy paths
re-resolved `default_device()`, so selecting a different runtime
(e.g. home → portable during commissioning) left the Runtime Details
card and render-time status polling bound to the old endpoint.

- Dashboard `setDevice` persists `mm_device` and reloads with the
  explicit `?device_id=`, so selection survives navigation, reloads
  and Studio restarts.
- `dashboard()`, media/audio/interaction render and proxy fallbacks,
  health `_pick`, reports and `resolve_runtime_device` all honor the
  persisted selection. Per-page selectors (audio, interaction,
  health, mobile, experience monitor) write the same cookie.
- `poll()` refreshes Runtime Details (name/mode/last-seen) from the
  `device` object in `/api/status`, dims and labels the reachability
  indicator when `reachable: false`, and ignores responses whose
  `device.id` no longer matches the current selection (stale-poll
  guard for rapid switching).
- An unreachable selected device stays selected and reports
  `unreachable` — commands are never silently retargeted. A stale
  cookie naming a deleted or non-runtime device falls through to the
  default. Studio-only change; no runtime/schema impact.

### Added — Playback-integrity diagnostic: compositor darkness probe

Optional, disabled-by-default `black_probe` subsystem: a bounded daemon
samples the real composited frame via `grim -t ppm -` at a configurable
rate (base `hz`, elevated `burst_hz` for `burst_window_s` after each
media transition) and emits `black_episode` events classified
`expected` / `unexpected` / `ambiguous` — correlated to exec_id,
scene_id, cue_id, asset and tracker context at episode start. Mid-clip
darkness under mapped content and seam darkness past
`transition_grace_ms` are unexpected; dormant/internal/no-content
darkness is expected; indeterminate contexts are ambiguous.

Honesty guarantees: unavailable capture (no grim/Wayland) reports
`unavailable` with a reason and retries; consecutive capture failures
report `degraded`; coverage, latency, actual intervals and missed
samples are measured, never synthesized — a non-running probe never
reports zero flashes. Compositor darkness is labeled
`compositor_grim` confidence — hardware-plane rendering can read
black while the display is lit; the field check (grim during
playback) and camera comparison decide physical truth.

Bounded by construction: single worker thread, hard subprocess
timeout (no overlapping grim), fixed ring buffers, episode-only event
writes, no work on playback-critical threads. Metrics surface on
`/status.black_probe`; teardown runs in the bounded shutdown steps.

### Fixed — Workshop speech detection: fragmented answers rejected (R0430)

`min_speech_ms` (300 ms) required CONTIGUOUS above-threshold frames: a
single 50 ms sub-threshold frame while below the minimum zeroed and
discarded the entire accumulated utterance. Natural syllable gaps,
plosive closures and breath pauses routinely dip below the detection
threshold inside the first 300 ms, so real guest answers fragmented
into sub-300 ms bursts — detected (`speech_started`), discarded, and
never completed. R0430: the operator's first answer produced three
speech-starts (peak −33 dBFS, 6.4 dB above threshold) and no
completion; only the repeated answer finished the scene.

An unqualified burst now holds a bounded **bridge window**
(`bridge_ms`, default 300 ms): the burst parks in EOS, resumed speech
continues accumulating (silent frames never count toward the
minimum), and silence outlasting the window discards the burst
exactly as before — isolated noise rejection is preserved. Qualified
utterances keep the full `end_silence_ms` endpoint window; response-
timeout, playback-suppression, classifying-session and session-reset
semantics are unchanged. `response_complete` now carries
`session_evidence` (speech_starts / qualified / discarded /
total_speech_ms / session peak) so rejected segments are visible on
the success path too. No provider VAD, sensitivity, calibration or
experience changes.

### Fixed — Orphaned AWAKENING after standalone playback (R0377–R0380)

Manual Studio playback (`play_media`, `/playback/play`,
`/playback/category`) lifts DORMANT→AWAKENING ("playback start") so
the clip presents on an awake mirror — but nothing ever handed the
state back. Natural EOF emitted `playback_completed` and restored the
black surface, yet the state machine stayed AWAKENING with the
director IDLE and no lifecycle owner; AWAKENING has no
`state_timeouts` entry, so the orphan persisted indefinitely and the
dormant-gated summoning rule (`required_state: ["dormant"]`) rejected
every voice activation until a manual Black/Dormant command.

Terminal playback events (`ended` / `stopped` / `error`) now hand the
wake back: when the event is current-generation, the state is
AWAKENING, and no lifecycle owner is active (director exec, GIE
session), the state machine transitions AWAKENING→DORMANT
("playback finished — no owner"). Experience-owned wakes are
untouched — the director still owns its lifecycle end-to-end — and
superseded-generation events cannot steal the wake from a successor
play. Natural EOF, explicit stop and playback failure all clean up;
voice activation eligibility rules are unchanged.

### Fixed — Intermittent black flashes between scenes (R0351)

`playback_completed`-driven scene transitions could expose the
persistent black underlay for ~0.6–1.3 s. Root cause: the end-hold
(the mechanism that pauses 450 ms before EOF so the final frame
stays mapped while the next scene's clip arms) armed ONLY when a
`MediaPlayerTimeChanged` event landed inside the last 450 ms —
libvlc 3.0 position events are coarse and can trail decode
(`POSITION_EVENT_SLACK_MS`), so on a large fraction of clip ends no
qualifying tick arrived → natural end → libvlc destroyed the video
window → black underlay for the full incoming-item startup.

The end-hold is now also armed by **wall clock**: container duration
(probe hint / libvlc length — file truth) + the item's `played_at`
anchor schedule a bounded executor probe that reuses the existing
serial-verified pause path. Fresh position evidence still wins —
when it contradicts the clock (pause drift the wall clock can't
see), the probe re-arms at the real margin (bounded retries) rather
than freezing early. Position ticks keep refining the arm exactly
as before; loops and internal frames remain excluded by design.
The held-frame release (`end-hold released — advancing over held
final frame`) is unchanged — the advance-over-hold seam was already
the commissioned path; this makes it reliable instead of lucky.

Log signature distinguishes arming source: `holding final frame …
(position window)` vs `… (clock armed)` vs `end-hold clock-armed —
no position tick`.

### Fixed — Cold-boot audio on same-named USB devices (commissioning)

The commissioned speaker and the USB microphone BOTH present the
generic card name "USB Audio Device" → ALSA assigns `Device` /
`Device_1` in enumeration ORDER, which is not stable across cold
boots. A name-commissioned output (`plughw:CARD=Device_1`) could land
on the microphone after shutdown+power-on; the runtime then
substituted `'default'` (wrong hardware) and the mixer burned ~70
reopens against it.

New `usb:` commissioned spec — `usb:VID:PID[@devpath][:serial]` —
resolved through the sysfs card inventory (`/sys/class/sound/cardN/
device → idVendor/idProduct/serial/devpath`), independent of ALSA
numbering AND card-name suffixes. `playback_devices()` /
`capture_devices()` now annotate each device with its USB identity
plus a ready-to-commission `usb:` spec (visible in
`environment_snapshot`).

Behavior corrections:

- Absent commissioned hardware is NEVER silently substituted with
  `'default'`: the mixer holds the commissioned intent, `out` stays
  closed, and health/readiness report `degraded` / `unresolved`.
- Every supervisor reopen RE-RESOLVES the spec against the current
  enumeration (`CARD=` finds the card's new name; `usb:` follows the
  hardware across renumbering); the existing `AudioHealthProvider`
  hot-plug path emits `device_disconnected` / `device_recovered`.
- Reopen backoff is bounded exponential (5s ×1.5 → 60s cap) and log
  output is throttled (attempts 1–3, then every 10th) — no more
  70-line identical error stream; a successful open logs RECOVERED.
- Mixer volume/mute/bus state is untouched by re-resolution (only
  the `aplay -D` argument changes).
- Diagnostics distinguish missing (`not enumerated`), wrong-
  capability (`present but has no matching endpoint`), ambiguity
  (`pin serial or @devpath`), init failure (open exception), and
  recovery. `audio_output_resolved` event records spec, resolved id,
  USB identity, and probe result at boot.

`resolve_output_device` no longer claims a `'default'` substitution;
`config.example.yaml` documents all spec forms. Legacy `CARD=` and
verbatim specs resolve unchanged.

### Added — Remote graceful shutdown (Device Power)

The Mobile Remote console gains a **Device Power** section with a
visually-separated "Shutdown Mirror" button, explicit confirmation,
in-progress messaging, and expected-vs-unexpected disconnect handling
(the connection dropping AFTER an accepted request is normal — the
mirror is powering off).

`POST /api/v1/system/shutdown` reuses the existing auth surface —
bearer token or remote session — with mutating-verb CSRF enforcement.
Requests are idempotent (a duplicate reports the in-flight request);
new experience/summoning/voice launches and manual plays return
`409 shutdown_pending` once accepted. `GET /api/v1/system/shutdown/
status` and the `shutdown` field in `/status` expose progress.

The `SystemShutdown` coordinator runs teardown on a worker so the
HTTP ack lands long before the OS is asked to power off: inhibit
launches → terminate active experience → `ctx.shutdown` (now returns
per-step results) → owned-child sweep → run-report flush → fixed
`sudo -n /sbin/shutdown -h now` (no user input, never prompts — a
missing sudoers grant fails fast and is logged, never reported as
success). Structured events: `shutdown_requested`, `shutdown_accepted`,
`shutdown_experience_terminated`, `playback_cleanup`, `report_flush`,
`os_shutdown_requested`/`os_shutdown_failed`.

**Privileged authorization (deployment):** grant ONLY the power-off
command — `/etc/sudoers.d/magicmirror-shutdown` via `visudo`:
`pi ALL=(root) NOPASSWD: /sbin/shutdown -h now`. Removal: delete the
file and restart `magicmirror-runtime`. On Windows/dev hosts the
command is absent, `os_shutdown_failed` is logged, and nothing else
changes — graceful degradation, never a false success.

### Fixed — Orphaned VLC on service stop (owned-process backstop)

Stopping `magicmirror-runtime` could leave a `cvlc` child holding an
open file on `/mnt/magicmirror`: graceful release runs under
`_play_lock`/the libvlc executor, and a wedged call made the shutdown
step abandon before children were reaped. All runtime-spawned children
(cvlc playback + underlay, ffmpeg canvas bake, ffmpeg decode, aplay
output) now register with a process-wide `OwnedProcessRegistry`; a new
`owned_children` teardown step SIGTERMs, waits a bounded grace, then
SIGKILLs survivors — only tracked PIDs, never name-matched processes.
Non-libvlc `media.shutdown` also no longer burns its grace polling a
nonexistent `_mp` attr.

### Added — Remote "Remember this device" persistent login

The Mobile Remote required the device API token on every reopen:
the session cookie's lifetime is `remote.session_hours` (12 h), and
no persistent credential existed — so daily re-entry was inherent.

The login page now offers an opt-in **"Remember this device for 30
days"** checkbox (default unchecked — unchecked login is unchanged).
Checked logins issue a revocable `mm_remember` credential cookie
(HttpOnly, SameSite=Lax, Path=/remote, Secure when served over HTTPS)
alongside the normal session. The runtime persists only a SHA-256
hash of the credential plus an api_token fingerprint in
`media_dir/remote_credentials.json` — the raw token is never stored
or logged, credential rotation invalidates remembered devices, and
logout revokes the entry server-side (not just the browser cookie).

A reopening browser with a valid credential re-mints a fresh session
+ CSRF transparently via `/remote/session`; console.js also probes
that path once on a mid-use 401 and retries before showing login.
Session signing still derives from `api_token`, so sessions and
remembered credentials survive restarts/reboots whenever the token
is configured — a runtime on an ephemeral (unconfigured) api_token
invalidates everything each boot by design. Note: cookies are not
Secure-flagged on the plain-HTTP LAN deployment; SameSite=Lax +
HttpOnly still apply.

Config: `remote.remember_days` (default 30), `remote.session_hours`
(default 12).

### Fixed — Mid-transfer stall: truncated body + silent stream EOF

Second production failure: 85.4 MB upload streamed ~54 MB, then the
connection died at 469.6 s — werkzeug raised `ClientDisconnected`
(400) mid-parse while the client was still draining. Two real defects
and a diagnostics gap:

- `_MultipartStream.read()` emitted the 42-byte closing boundary but
  never counted it in `_pos` — `tell()` under-reported and a follow-up
  read could hit the exhausted-source path.
- A source file shrinking mid-upload made `read()` return `b""` early:
  the client would stop sending while Content-Length stayed exact —
  deadlock until timeout. `read()` now raises `OSError` immediately.
- Both sides now record what the wire actually did: runtime wraps
  `wsgi.input` in a byte counter → `asset_upload_failed` events carry
  `exception_class`, `bytes_consumed`, `content_length`, traceback;
  `asset_upload_body` reports consumed bytes. Studio `upload_asset`
  failures carry `emitted X/Y bytes in Ns`.

Live regression tests run the REAL runtime app on a real werkzeug
socket: raw-socket truncation asserts the `ClientDisconnected` event
fields, and a ~1 KB/5 ms throttled body verifies slow-but-progressing
transfers complete.

### Fixed — Asset upload 400: requests chunked the streaming body

Production commissioning of the transfer-reliability change surfaced an
immediate upload failure: `asset_upload_start` with
`content_length: null`, then `asset_upload_failed` — werkzeug's
`400 Bad Request` 2 ms in. Root cause: `requests.prepare_body` applies
`Transfer-Encoding: chunked` to ANY body it cannot `len()` — even when
the caller supplied Content-Length — so the generator-based stream
shipped chunked framing the runtime's werkzeug server cannot parse.
Studio's timer appeared "stuck" because urllib3 drains the whole body
before reading the response (no client-side Expect/100-continue), so
the client kept pushing 58 MB into a request that had already failed.

Correction: `_MultipartStream` (io.RawIOBase) exposes `__len__`,
`read(n)` and `tell()` — `super_len` succeeds, requests sends a real
Content-Length, no chunked encoding, still zero whole-file buffering.
Regression tests reproduce against a live local werkzeug server
(small file + representative 58 MB): Content-Length present, no TE
header, multipart parses, bytes verbatim.

### Fixed — Asset transfer reliability + unbounded runtime.log

Intermittent 120 s read timeouts deploying a 58 MB clip to the Pi:
the runtime never logged the POST, so the stall was invisible. Root
cause could not be proven from evidence (Wi-Fi stall mid-body is most
consistent with the device-disconnect event + silent journal), but the
path had five confirmed defects, all corrected:

- **No arrival diagnostics** — the upload body is parsed lazily; a
  request that dies mid-transfer produced zero log lines. The handler
  now logs `asset_upload_start` on arrival (before touching the body),
  `asset_upload_body` after receive (bytes + receive_s), and
  `asset_upload_complete`/`asset_upload_failed` with staged timings —
  all carrying the Studio-issued X-Correlation-ID end to end.
- **`.part` leakage + no truncation check** — a mid-read failure or
  crash left scratch files; a short body was only caught by checksum.
  `store()` now removes `.part` on ANY failure, verifies received size
  against Studio's declared `file_size`, and boot sweeps stale `.part`.
- **No in-flight dedup** — concurrent uploads of the same asset shared
  one `.part` → corruption. Per-asset upload slots return 409.
- **Whole-file memory buffering** — `requests` `files=` encoded the
  entire 58 MB body in memory. `upload_asset` now streams a hand-rolled
  multipart generator with an exact Content-Length, and uses a bounded
  connect (10 s) + size-scaled read budget (≥120 s, floor 256 KiB/s).
- **Blind timeout failure** — a response lost after the runtime stored
  the asset reported failure while the device was actually deployed.
  `api_transfer` now reconciles the runtime index (checksum match)
  before reporting: reconciled → synced + `reconciled` flag in the
  response; not-deployed → 502 with the original error.

Studio UI: the ⇪ Pi button disables per-asset while a transfer runs,
ticks elapsed seconds, reports success/reconciled/failure, and the
list auto-refreshes deployed/stale badges on completion.

Logging: `EventManager` now rotates runtime.log via
RotatingFileHandler (config `log_max_mb` 10 / `log_backups` 5 —
previously unbounded, reached ~671 MB). Werkzeug access logging is
silenced to WARNING so routine 200 polling stops drowning the journal.

`tests/test_asset_transfer.py` — 13 regression tests.

### Fixed — Media Library asset replacement losing Character/Category

Replacing a video clip appeared to strip the asset's Character and
Category. Two compounding defects, both frontend/root-cause plus one
backend hardening gap:

- `media.html`: the `replaceFile` input was nested inside the `#dz`
  dropzone whose `onclick` opens the UPLOAD picker — the synthetic
  `.click()` that opens the replace picker bubbled into `dz` and opened
  the upload picker as well. Answering that dialog ran `api_upload`,
  minting a NEW asset with the blank `up_char`/`up_cat` defaults — the
  "replaced" clip showed `—` for Character/Category. The input is moved
  outside `dz` and the dropzone click handler now ignores clicks from
  nested file inputs.
- `media.html`: the edit modal's character select only listed
  `status="active"` characters (and the category select only the enum),
  but the DB legitimately holds archived ids / legacy values. A select
  assigned an unrepresentable value reads `''` — the next Save PUT a
  clearing `null`/`''` over the stored assignment. `editAsset` now
  injects a synthetic option so the current value round-trips; an
  explicit "—" selection remains the deliberate clear.
- `media.py`: a failure after `save_stream` (inspect/checksum/commit)
  could strand the asset — `storage_path` pointed at the archived
  revision. Any post-archive failure now restores the archived file and
  drops the partial upload; a commit failure also rolls back the row.
- `api_replace` verified to only ever touch file-derived fields
  (+ optional explicit `name`); `api_update` semantics pinned: absent
  fields preserve, explicit `null` clears.
- Six regression tests in `tests/test_media.py` covering full metadata
  preservation, archived-character preservation, failed-store and
  post-store failure restoration, and update absent-vs-null semantics.

### Fixed — Summoning Sequences Studio display flicker

A saved sequence intermittently "disappeared" from Studio with
"sequence data unavailable — the device may be offline". Root cause:
`refreshSequences()` nulled the list on ANY failed fetch — every
transient proxy error/timeout blanked the panel until the next 2 s
poll succeeded. Two real aggravators: the fetch had no timeout
(overlapping polls could stack + resolve out of order), and
`/speech/sequences` waited on the engine lock the activation path
holds across `director.start` (subsystem calls can block past the
5 s proxy timeout).

- Studio: last-good list preserved on failure with a stale-data
  badge (last successful refresh time + error detail); request
  generation guard drops superseded responses; an in-flight guard
  prevents overlapping fetches; an 8 s `AbortController` bounds the
  wait; empty-list vs unavailable vs loading are distinct states;
  the rule-target dropdown isn't rebuilt under focus; unsaved form
  edits are untouched by refresh.
- Runtime: `SpeechEngine.sequences()` now bounds the lock wait
  (0.75 s) and serves a write-maintained cache — a management read
  can never stall behind an activation's director start.
- Studio logs proxy failures (`speech proxy call failed …`) instead
  of silently surfacing 502s.
- `tests/test_sequence_refresh_resilience.py` — 11 regression tests.

### Added — Summoning Sequences (Christmas MVP)

First-class summoning sequence entities: a voice activation rule can
now target an ordered arc of experiences — each successful summon
launches the next encounter through the Experience Director, exactly
one experience per summon, nothing auto-chaining. Persisted on-device
inside `.speech.json`; fully functional offline. See
`docs/summoning-sequences.md` for the audit, data model, API,
compatibility, deployment and commissioning details.

- `runtime/speech/sequencer.py` — `validate_sequence(s)` +
  `sequence_to_group` (sequences reuse the ExperienceSequencer's
  selection/history/cooldown machinery); new end-of-sequence cooldown
  (`eos_until`) that replaces inter-summon cooldown on the final
  member and deterministically resets progression on expiry;
  corruption-tolerant `restore()`.
- `runtime/speech/rules.py` — `target_type` + `sequence_id` on rules;
  `experience_id` required unless a sequence is targeted. Legacy
  inline `group` rules unchanged.
- `runtime/speech/engine.py` — sequence store, CRUD with auto
  revision bump and referenced-delete guard, sequence resolution in
  `_evaluate` (`sequence_missing`/`sequence_disabled` rejections),
  sequence metadata in activation ctx + events, in-flight reset
  guard, `sequences` key in the persisted blob.
- `runtime/api.py` — `GET/PUT/POST /speech/sequences`,
  `DELETE /speech/sequences/<sid>` (409 when rule-referenced),
  `POST /speech/sequences/reset` (409 while a run is in flight);
  `/speech/groups/reset` gains the same in-flight guard.
- `runtime/main.py`, `runtime/reporting.py` — sequence specs restored
  at boot; `trigger.sequence`/`trigger.theatrical` ride
  `experience_started` into Run Report records
  (`trigger.kind=voice_activation`).
- Studio Interaction page — Summoning Sequences management card
  (create/edit/enable/delete/reorder/terminal/dual cooldowns, live
  progression, confirmed reset, unpublished-reference warnings) and a
  Target Type selector on the voice-rule form.
- Remote console — Summoning Sequences section (name, enabled status,
  spoken phrases, progression, last/next, cooldowns, confirmed reset)
  plus a clearly distinguished standalone Voice Activation Rules
  phrase reference. `/speech/sequences` added to the contract tests.
- `tests/test_summoning_sequences.py` — 58 tests: validation,
  progression, completion-only advancement, abort/fault/failed-start
  retention, in-flight/duplicate/late-event protection, sequence
  independence, both cooldowns (no stacking), terminal flag, EOS
  auto-reset, manual reset, restart persistence, interrupted-run
  recovery, corrupted-snapshot tolerance, revision/reorder semantics,
  API contract + auth, report metadata, legacy compat.

### Added — Magic Mirror Remote (Sprint 1A, mobile operator console)

A mobile-first operator console hosted by the runtime's existing
Flask app at `/remote` — operate a deployed mirror from an iPhone on
the trusted LAN without desktop Studio or internet. No extra server
process, database, or build step; all assets self-hosted under a
self-only CSP. The console is a client of the existing `/api/v1`
contract — no business logic duplicated, no subsystem internals
touched. See `docs/sprint-1a-remote-report.md` for the architecture,
API capability mapping, security design, deployment + iPhone
instructions, commissioning checklist, limitations and rollback.

- `runtime/remote/` blueprint: one-time operator login (the device
  API token as passphrase, `hmac.compare_digest`, IP rate-limited),
  signed session cookie + per-session CSRF token, logout, security
  headers, `remote.enabled` kill switch. `/api/v1` accepts the
  session as an alternate credential; mutating verbs additionally
  require `X-Remote-CSRF` plus same-origin `Origin`/`Sec-Fetch-Site`
  checks, so ambient-cookie cross-origin requests cannot drive
  commands. The token is never embedded in served HTML/JS.
- `GET /api/v1/experiences` — deployed-experiences list adapter
  (id, name, version, character, armed flag) for the launcher.
- `POST /experiences/start` accepts `source:"remote"` — recorded in
  the `experience_started` event's `trigger.source` so Run Reports
  retain launch provenance.
- `GET /status` now returns `uptime_sec` + `started_at` on the
  runtime-process boot clock — the human-readable uptime contract
  both the Remote dashboard and the Studio uptime card read.
- `/speech/*` endpoints and `/capabilities` now guard the optional
  speech engine being `None` (honest "unavailable" instead of 500s
  on `/status` and every speech route when init fails).
- `studio/templates/dashboard.html` — uptime card renders
  human-readable runtime-process uptime from the new contract.
- `tests/test_remote.py` — 30 tests covering the §10 matrix
  (routes, session+CSRF auth, unauthorized commands, launch/overlap,
  abort/dormant, volume readback, interaction config + calibration
  lifecycle, uptime semantics, group reset, unavailable states).
- Calibration bootstrap (§7) verified and documented: awakening
  incantation recognition does NOT depend on ambient calibration
  (ASR path is ungated); the interaction VAD threshold does
  (`ambient_dbfs or -60` + margin). Failed/cancelled calibration
  preserves the previous floor.

### Added — Voice activation rules view in Remote; Studio rule-edit merge fix

- The Remote's sequences panel is now **Voice Activation &
  Summoning**: every enabled rule shown read-only — name, enabled
  status, prominent primary phrase, expandable alternative phrases,
  resolved target-experience name, cooldown, required state — plus
  inline sequence progress/reset for grouped rules. Optimized for
  iPhone reference in low light; management stays in Studio.
- **Defect fix:** Studio's rule Save posted only form fields, so the
  runtime normalized absent keys to defaults — every save stripped
  `group` (the summoning spec), `scene_id`, `allow_partial` and
  `priority`, silently destroying summoning sequences. `saveRule()`
  now merges over the stored rule in edit mode; regression-tested.

### Fixed — Remote Console commissioning defects (physical, iPhone Safari)

Found on Pi 5 + iPhone Safari commissioning despite a green suite —
the suite never bound console.js to real routes.

- `pollSlow()` called `renderSpeech()` which was never defined —
  the `ReferenceError` killed every render after it (audio, exp
  list, sequences, runs, network) while earlier renders and the
  connection pill kept working. `renderSpeech` now exists and every
  render call is fault-isolated via `tryRender`.
- Launcher hard-coded `/experiences/start` (director path); classic
  sequence-kind experiences deploy+run via `/experiences/deploy` +
  `/experiences/execute`. Launch now dispatches on the list's `kind`.
- `api()` could reject (network error/hang) — one bad request killed
  the whole `Promise.all` poll. `api()` now never rejects and has an
  8 s `AbortController` timeout; `boot()` no longer leaves a blank
  page when the session probe fails.
- Loading placeholders had no error path — panels now render
  explicit "unavailable (HTTP n / no response)" states instead of
  `loading…` forever.
- Commands reported "accepted" on any 2xx without confirming effect —
  abort/dormant/awaken/calibrate-cancel now poll the runtime until
  the resulting state lands ("applied — mirror dormant") or report
  "awaiting state confirmation" honestly.
- Sequence-engine runs now display in the running banner and gate
  the launch buttons (previously director-only); completed launches
  surface the final Run Report outcome in the launcher card.
- Dashboard Version field is now bound (`/system/lifecycle`).
- New contract tests: every literal `api()/cmd()` path resolves on
  the real Flask url_map, every `renderX()` call has a definition,
  every `$("id")` exists in index.html, the full poll set returns
  ok envelopes, and sequence-kind launch/stop works end to end.

### Fixed — Long-Uptime AV Synchronization (permanent correction, R0115–R0117)

**Physically accepted December 16, 2026** — 24 h 47 m soak (R0160):
45 ms peak exec-window queue, 234 idle silence skips, zero
underruns/late-writes, lip sync confirmed good by Rick at every
checkpoint. Tagged `production-av-uptime-accepted`.

Root cause proven by physical subsystem isolation: the process-lifetime
aplay stream is fed by `Mixer._loop`'s monotonic 20 ms write clock while
the USB codec drains on its own hardware clock — a sustained ~54 ppm
divergence accumulated queued PCM in the pipe+ALSA buffers
(≈1,040 ms after ~5.4 h idle, measured via `FIONREAD`; R0116).
`POST /audio/output/reopen` cleared it with the player untouched
("lip sync is back to normal", R0117). Restart fixed it the same way —
a new stream starts with empty buffers.

- **Bounded-queue regulator shipped ON** (`runtime/config.py`
  `audio.sink_queue_cap_ms: 40`, `runtime/audio_mixer.py`): while the
  measured pipe queue exceeds the cap, the mixer withholds **generated
  idle silence only** — ticks with no contributing source. Authored
  frames always write, including frames that decode to zeros (the
  suppress test is `not weighted`, never frame amplitude — authored
  media silence is content, not discardable padding). The queue rides
  at ≤ cap + one frame, drains at hardware rate when suppressed, and
  the idle→active transition adds ≤ cap ms — bounded at 40 ms ≈ two
  frames of cushion over the healthy ~0 ms baseline, far under the
  ~450 ms ALSA operating latency and lip-sync perceptibility. Config
  `0` or `POST /audio/queue_cap {"ms": 0}` rolls back.
- **Diagnostic integrity** (P1C): `request_to_playing_ms` no longer
  reports negative spans — `tracker.played_at`/`vout_at` were once-set
  gates never cleared per play (play #2's fresh `requested_mono`
  subtracted play #1's stamp, yielding ≈ −uptime; R0116/R0117).
  `stream_id` is now a session-unique serial from the mixer's lifetime
  open counter (was the per-instance `open_count`, which reset to 1 on
  every reopen). Operator vs supervisor reopens are counted
  separately (`manual_reopens`/`reopens`) and a `_manual_reopen` guard
  closes the race where the supervisor fired its own reopen inside the
  operator's close→open window (R0117's opens=3/reopens=2 for one
  action). av_link distinguishes `armed_at_mono`/`arm_to_release_ms`
  (arm-for-playback) from `released_at_mono`/`attach_to_release_ms`
  (resource lifecycle, ≈ clip duration by design).
- **P2 — Audio Lab operator control**: "Reopen Audio Output" button —
  idle-only with confirmation, refusal surfaced, stream
  identity/uptime/queue readout refreshed from the status snapshot.

### Added — Long-Uptime AV Synchronization Diagnostics (P1B/P1C)

Observational instrumentation + operator-controlled isolation levers
for the audio-late-after-hours investigation. **No playback timing
change**: 250 ms `av_sync_ms`, seamless/loop/end-hold/abort/dormant,
mix/ducking/suppression all unchanged; the queue-cap regulator ships
`0` = off.

- **Sink-queue evidence** (`runtime/audio_mixer.py`): per-write pipe
  occupancy `pipe_queue_ms` via `FIONREAD` on the aplay stdin pipe
  (kernel-measured, never estimated; `null` off-Linux), ALSA kernel
  delay readback `alsa_delay_ms` via `/proc/asound/.../status`,
  lifetime + exec-window maxima (`pipe_queue_max_ms`,
  `pipe_queue_max_ms_win`, `alsa_delay_max_ms`, `_win`),
  `pipe_full_writes`, `silence_skips`. Stream identity: `stream_id`
  (`open_count`), `opened_mono`, `uptime_s`, mixer `reopens`,
  `sink_queue_cap_ms`.
- **Exec-window counter integrity** (`runtime/reporting.py`): record
  init calls the new `mixer_window_reset` provider so a run's queue
  maxima cover ITS window; `audio.queue_max_ms_exec` /
  `audio.alsa_delay_max_ms_exec` ride the report. Lifetime maxima
  remain separate — never a lifetime-max subtraction presented as a
  per-run max.
- **Media/AV anchors** (`runtime/media_engine.py`,
  `runtime/av_link.py`): tracker `requested_mono` +
  `request_to_playing_ms`, backend `playback_count` +
  `idle_since_last_play_ms`; av_link `released_at_mono`,
  `release_reason`, `attach_to_release_ms`, `attach_at_mono` — the
  play→attach→arm→release gate spans in one clock domain.
- **P1B isolation levers**: `POST /audio/output/reopen` — controlled
  aplay teardown while the player stays up (idle-only; refused while
  sources are live); `GET/POST /audio/queue_cap` — bounded-queue
  regulator suppressing queued *silence only* beyond the cap (content
  frames always written; live-only, deliberately not persisted);
  `GET /audio/output` — live queue evidence. Studio proxies:
  `/audio/api/output*`, `/audio/api/queue_cap`. All logged as events.
- **Docs**: `docs/commissioning.md` §v0.13 — soak checkpoint table +
  P1B isolation procedure; `docs/observability.md` clock-domain model
  + evidence matrix rows; `docs/run-report-guide.md` sink-queue
  evidence walkthrough.

### Added — Christmas Readiness & Experience Lifecycle

- **P1a — experience-driven ambient calibration**
  (`runtime/interaction/engine.py`, `runtime/subsystems.py`,
  `shared/experience_contract.py`): new `interaction.calibrate` cue —
  the Director can run a magical-awakening calibration ritual instead
  of an operator opening Studio in front of guests. The engine owns an
  async state machine reusing the existing capture pipeline (no second
  capture process): configurable observation window, quiet-room
  qualification (peak ceiling, contamination budget, p90–p10 stability
  spread), bounded timeout, graceful retries, and speech-contaminated /
  unstable sample rejection. Progress/retry/terminal events
  (`interaction.calibration_*`) are scene-transition ready; the prior
  valid `ambient_dbfs` is preserved on failure or cancel; voice
  activation is suspended for the window and restored after; `arm`
  refuses while calibrating. Contract 1.2.0.
- **P1a — R0103 null-ambient root cause**: Studio `/interaction/calibrate`
  called `provider.calibrate()` directly — the result never flowed
  through `update_config`/persistence, so a restart reverted to
  `ambient_dbfs: null` (effective threshold −53.7 dBFS ≈ resting TV
  level — exactly the R0103 evidence). API calibration now routes
  through the engine and persists via `update_config`.
- **P1b — summoning sequences** (`runtime/speech/sequencer.py`,
  `runtime/speech/engine.py`, `runtime/speech/rules.py`): activation
  rules accept a `group` spec — repeated summons deliver ordered or
  controlled-random distinct encounters. Only a *completed* execution
  consumes the encounter; aborted/faulted leaves the member next and a
  persistent failure is recorded `failed` after `max_failures` so the
  sequence still advances. Group cooldowns, optional wrap, and a
  theatrical `unavailable_experience_id` with a re-trigger guard.
  In-flight activations reject `group_in_flight` — overlapping
  launches are impossible. Selection evidence (candidates, reason,
  history, cooldown) rides `speech.activation.matched`/`.rejected`
  into Run Reports; `speech.sequence_updated`/`sequence_reset` events;
  group state persists in `.speech.json` across restart; operator reset
  via `POST /speech/groups/reset` (Studio `/api/speech/groups*`).
  Speech contract 1.2.0; rules without `group` are unchanged.
- **P2a — asset referential integrity & revision workflow**
  (`studio/routes/media.py`, `studio/models/media_asset.py`):
  - Delete protection now scans directed-experience `definition` and
    `published_definition` JSON — not just responses/sequence steps —
    and returns the dependent list in the 409 body. This is the
    confirmed delete-then-reimport defect's protection path.
  - New `POST /media/api/<id>/replace`: revised file under the SAME
    asset_id — references and published definitions keep working;
    version bumps, checksum/meta refresh, prior file retained;
    `sync_state` → `pending` (deployed copies are stale until an
    explicit transfer — never auto-synced).
  - New `POST /media/api/<id>/rollback`: restores the most recent
    retained revision.
  - Asset API reports `deployed` + `deployed_stale` (runtime checksum
    ≠ Studio checksum) for Studio-vs-Runtime deployment status.
  - Upload/meta-sync now carries `version` + `checksum_sha256` so the
    runtime index and Run Reports pin the exact revision played
    (`assets[]` entries gain `checksum_sha256` + `revision`).
- **P2b — Run Report execution isolation** (`runtime/reporting.py`):
  R0093–R0096 cross-execution leakage fixed — post-close context
  collection only mutates a record the event actually owns (foreign
  `exec_id` events are journaled as `context_foreign_exec`, never
  merged into structured fields); `manual_playback` matching only owns
  unattributed playback events; close-time av/audio/final_state
  snapshots are taken at close before heavy init; mixer counter deltas
  stamp both window edges (`mixer_stats_start/end_elapsed_ms`); the
  writer drains closings before inits and closes wake the writer
  immediately instead of waiting a flush interval.
- **P2c — Run Report final-state completeness**: `final_state` was `{}`
  on every report (provider signature mismatch swallowed silently) —
  fixed, and an unavailable snapshot now reports `available: false`
  with a finding instead of masquerading as verified cleanup. The
  Director now emits `scene_completed` for the still-open scene before
  the terminal event — clean completions no longer leave scenes
  `open_at_termination` (genuinely interrupted runs still do, honestly).
- **Monitoring — observational AV-sync instrumentation** (no behavior
  changes): `MixSource.arm_to_first_frame_ms` (gate-release→audible
  latency), mixer `write_gap_max_ms` (worst write-loop pacing gap),
  tracker `playing_to_vout_ms` (presentation latency), and
  `final_state.clock.wall_minus_mono_ms` (NTP/suspend divergence since
  process start). These are the measurable suspects behind the
  unproven uptime↔lip-sync relationship.
- **Contracts**: `INTERACTION_CONTRACT_VERSION` 1.2.0,
  `SPEECH_CONTRACT_VERSION` 1.2.0; capability manifests updated;
  `docs/examples/magical-awakening-calibration.json` acceptance ritual
  + `docs/examples/summoning-sequence.json` operator config example;
  Run Report schema documents `calibration`, asset identity fields and
  the `context_foreign_exec` scope.
- **Regression coverage**: calibration success/noise-rejection/retries/
  timeout/cancel/persistence/mode-restore; ordered+random sequencing,
  cooldowns, theatrical unavailability, failure semantics, persistence
  and reset; asset delete protection incl. directed definitions,
  replace/rollback, deploy-status flags; report isolation and
  final-state reconciliation.

### Fixed — Loop→Response Replacement & Commissioning Hardening (R0073–R0077)

- **P1 — loop→non-loop replacement** (`runtime/media_engine.py`):
  confirmed root cause for the ~8 s early-audio / one-extra-iteration
  defect seen in five consecutive Pi-5 runs — the MLP `repeat`
  playback mode was still armed when `next()` was called, so libVLC
  honoured one more outgoing iteration before the appended item
  mapped, and a `playing` verdict checked only player *state* (still
  Playing the outgoing item), releasing the gated incoming audio
  against the wrong native item.
  - Repeat mode is now cleared **before** any advance/fresh-list
    decision and re-armed after the play commits.
  - `next()` is verified against synchronous native item identity
    (`get_media` mrl); an advisory success that didn't advance forces
    `play_item_at_index`, then falls back to a fresh one-item list.
  - `playing`/`vout`/`paused` verdicts and the reconcile net now
    require the observed native item to be the tracked item
    (`idx == _item_pos` when provable) — a stale outgoing-item Playing
    can no longer arm the incoming generation or release its audio.
  - The seam claims the appended item index optimistically, so
    outgoing-item events can never satisfy the incoming generation.
  - New diagnostic: `media.identity_mismatch` journal event when
    requested-vs-observed item identity disagrees >1.5 s, carrying
    `expected_item`/`observed_item`/`mismatch_ms`; tracker stamps
    `playback_mode` (repeat|default) on every lifecycle event.
  - Lifecycle verify tasks now bind the event name/serial at submit
    time — the drain's late-bound lambda let a queued verify run under
    the *next* dequeued event's name during bursts (duplicate/mislabeled
    verdicts; found via the new identity gating tests).
  - Fresh-list paths (`_fresh_list`, `play_list`) now release a
    lingering pause — a superseded end-hold could otherwise freeze the
    reused player under the new generation.
- **P2 — silence vs unrecognized speech**
  (`runtime/interaction/engine.py`, `runtime/speech/engine.py`,
  `runtime/subsystems.py`): session speech evidence now lands on
  `interaction.timeout`/`interaction.unrecognized`
  (`speech_starts`/`qualified_utterances`/`discarded_starts`/
  `peak_dbfs`/`total_speech_ms`) so incidental acoustic activity is
  distinguishable from a qualified utterance; completed-but-unmatched
  finals flow recognizer → GIE (`on_unmatched` → `queue_unmatched`)
  and journal as `interaction.unmatched_utterance`.
- **P2 — configurable early fallback**: new `unmatched_grace_s`
  interaction knob (default `0` = unchanged full-window behavior;
  validated < `response_timeout_s`). When enabled, a qualified
  utterance that produced no category match ends `unrecognized` after
  the grace while quiescent — new speech activity keeps the window
  open (guest corrections preserved); `interaction.classified` still
  wins outright.
- **P3 — Run Report integrity** (`runtime/reporting.py`,
  `runtime/speech/engine.py`, `shared/execution_report.py`):
  - `speech.interaction.session_ended` now carries `exec_id` — the
    owning exec record sees it; post-close arrivals still reconcile
    `ended_ms`/`restored_mode`/`reason` via the post-context tail
    (structured collection now continues past close, not just journal
    append).
  - Scenes that never emit `scene_completed` reconcile to
    `open_at_termination` instead of reading as dropped transitions;
    `provenance.finalized_at` stamps the finalized record.
  - `media.item_transitions[]` derives requested-vs-observed native
    item identity per `playback_started`/`loop_boundary`/
    `identity_mismatch` event.
  - `derive_warnings` flags `media.identity_mismatch` occurrences —
    the five zero-warning defective runs would now warn.
- **Regression tests**: 8 libVLC-harness tests covering
  repeat-cleared-before-advance ordering, stalled `next()` forced via
  `play_item_at_index`, unadvanceable → fresh list, stale-Playing
  identity drop, pending loop-restart invalidation and the mismatch
  diagnostic; 10 interaction/speech tests covering speech evidence,
  grace fallback (off/early/deferred/classify-wins), config
  validation and recognizer→GIE wiring; 3 Run Report tests.
- **Acceptance fixture**: `docs/examples/r0073-replacement-fixture.json`
  — intro → looping listen (armed interaction) → classified/fallback
  non-loop response → farewell → dormant, with physical + report
  expectations documented per branch.

### Added — Execution Observability & Diagnostics (Run Report, report schema 1.0)

- **Canonical execution record** (`shared/execution_report.py`): one
  JSON Run Report per execution — directed experience, manual playback,
  standalone audio, voice activation, interaction test, simulated
  rehearsal — with identity/provenance (run id, trigger, definition
  hash, build + dirty-tree flags), effective configuration snapshot
  with YAML-vs-override discrepancy detection, environment snapshot,
  embedded definition + asset manifest, scene/cue timeline, Director
  decision trace, media/audio/interaction/speech evidence, unified
  chronological journal (seq + UTC + monotonic elapsed, execution vs
  context scope, ±30 s window), bounded resource samples, final-state
  reconciliation, operator observations, external-recording reference,
  privacy controls (transcript modes; raw audio never captured) and
  telemetry self-reporting (dropped events, persistence failures).
- **Runtime recorder** (`runtime/reporting.py`): `ExecutionRecorder`
  subscribes as an EventManager listener — O(1) appends on producer
  threads, all I/O/provider work serialized on a daemon writer thread;
  `ReportStore` persists atomic `.open.json` partials (≤2 s flush),
  finalized records + bounded index, boot-time recovery of
  crash-interrupted runs, and count/byte retention. ~6 µs/event
  measured incremental cost.
- **Event bus**: every entry now stamps `seq` and `t_mono`; a
  non-blocking listener hook feeds the recorder.
- **Instrumentation** (observational only — no lifecycle ownership
  changes): Director emits trigger provenance, `definition_hash`,
  `transition_evaluated` decision trace (candidates, condition values,
  selected/rejected — including zero-candidate events) and
  `event_rejected` (duplicate/stale-exec); cue events carry
  correlation ids, dispatch/ack and outcome evidence; interaction
  events carry threshold/margin/ambient/peak levels; speech events
  carry grammar, candidates, scores and session mode-restore evidence.
- **Runtime API**: `GET /api/reports`, `GET/DELETE /api/reports/<id>`,
  `POST /api/reports/<id>/observations`, export routes, and
  `/api/reports/status`; experience start accepts trigger provenance.
- **Studio**: `/reports` blueprint — searchable history with filters,
  progressive-disclosure detail (timeline, decisions, media/audio,
  interaction/speech, config diff, environment, journal, final state),
  operator observation form with acceptance statuses, recording
  reference/notes, and JSON/CSV/PDF export buttons — identical for
  live and simulated devices.
- **Exports**: JSON (authoritative), CSV journal export, and a
  zero-dependency PDF (`shared/report_pdf.py`) — all rendered from the
  same canonical record.
- **Persistence & recovery**: crash mid-execution loses at most one
  flush interval of journal; orphan partials finalize on next boot as
  `interrupted` with `telemetry.recovered`.
- **Docs**: `docs/observability.md` (architecture, coverage matrix,
  timing/correlation/persistence model, limitations, measured
  overhead), `docs/schema/run-report.schema.json` (normative v1.0),
  `docs/run-report-guide.md` (operator guide + external video
  correlation), `docs/capabilities/v0.10-observability.yaml`,
  fixture records in `docs/examples/reports/`.
- **Config**: `reporting.*` block — enabled, transcript_mode,
  context_s, max_events_per_exec, flush/sample intervals, max_open_s,
  retention_reports, max_storage_mb.
- No changes to playback, mixing, capture or lifecycle ownership;
  `production-av-accepted` preserved; AV compensation and Nice List
  Check branching left as-is — the reports exist to diagnose them.

### Fixed — Interactive Reliability Remediation (physical commissioning)

- **P1 · Continuous media looping (R0053)**: looping clips played once
  and froze on the final frame — the MLP playback mode was never set
  (per-media `input-repeat` is not honoured reliably under the list
  player), loop-end emitted a one-shot terminal event, and embedded
  audio was attached with `loop=false`. Now: `set_playback_mode`
  follows the requested loop flag after play is armed, loop boundaries
  retire stale terminal events and restart the item when libVLC fails
  to repeat, and attached embedded audio inherits the loop flag —
  `media.loop_boundary` events carry generation/item/iteration.
- **P2 · Non-dialogue media no longer suppresses the microphone**:
  `_audio_surface_active` counted ANY sounding media instance as
  "mirror talking", so a non-dialogue listening loop held guest
  detection closed for the whole scene. Audio instances now carry an
  explicit `suppress_detection` flag derived from the cue/asset
  `dialogue` declaration (voice bus always suppresses; declared
  dialogue suppresses; everything else does not) and mic suppression
  counts only flagged instances. Classify-session response timeouts
  now apply in every active interaction state, not just listening.
- **P3 · Speech latency decomposed**: the single `latency_ms` figure
  (utterance-span-to-final) is now split into distinct measurements —
  onset→first-partial, onset→end-of-speech, onset→final,
  final→classify — surfaced on recognition events, classification
  evidence and the Interaction Lab, enabling perceived
  guest-to-character response-latency calculations.
- **P4 · Studio operational defects**: Run Report filters now apply to
  all listing sources (in-memory history and open records were merged
  unfiltered; date params were not URL-encoded); Dashboard volume
  shows mixer-effective readback instead of the stored config value;
  Interaction Lab caches capture-device enumeration (a transient
  `arecord` failure no longer renders "no capture devices") and the
  event journal widens its fetch window so interaction events are not
  pushed out by media chatter; manual playback gains a Loop control
  wired to the corrected loop lifecycle; rehearsal adapter-completion
  cues now advance on injected terminal events — the injected
  `playback_completed` IS the simulated observed end-state.
- **P5 · Run Report integrity**: exec-owned embedded audio joins its
  experience record and never spawns orphan `audio_playback` reports
  (`embedded` instance flag + `exec_id` threading through
  AvLink/MediaEngine); a second `playback_started` advisory event can
  no longer open a duplicate `manual_playback` record; playback events
  carry `exec_id`, `gen`, `item_index`, `loop_iterations` and
  `player_session` for unambiguous lifecycle identity; the
  effective-config snapshot now overlays runtime-applied subsystem
  values (engine `_cfg`, mixer master/media volume, AV sync) with an
  explicit `discrepancies` + `applied` + `interaction_readback`
  record; cumulative mixer counters are attributed per-execution via
  a `mixer_stats` start/end delta; `final_state` remains the
  at-termination truth and a delayed `final_state_verified` snapshot
  reconciles cleanup (`cleanup.resolved`/`persistent`/`new`); Studio
  provenance (`studio_build`) fills `provenance.studio` on
  rehearsal/simulated reports.
- **Commissioning fixture**:
  `docs/examples/r0053-loop-fixture.json` — importable single-scene
  loop package reproducing the R0053 case for repeatable Pi 5
  acceptance runs.

### Added — Interactive Response Branching (interaction contract 1.1)

- **Scene-scoped response classification**: `interaction.arm` /
  `interaction.await` cue params accept a declarative `responses` spec
  (`categories → phrases`, `match` exact|contains|fuzzy,
  `fuzzy_threshold`, `confidence_min`, `timeout_s`) — validated at
  import/authoring (`validate_responses_spec`), nothing
  experience-specific in code.
- **Speech engine 'interaction' mode implemented** (previously
  reserved): `begin_interaction` swaps the recognizer grammar to the
  session's category vocabulary, gates frames on the session's
  listening state (character dialogue can't classify; a silent
  listening loop doesn't inhibit), skips global rule evaluation, and
  classifies each final — longest matching phrase wins ("i have not"
  never lands in "i have"), ties and sub-threshold matches reject to
  `speech.interaction.unmatched` while the session keeps listening.
  `end_interaction` restores the prior mode + global grammar — runs on
  classified / unrecognized / timeout / cancelled / abort alike.
- **GIE classify sessions**: end-of-speech recycles to listening while
  the response window runs; `queue_classify`/`classify` accept the
  speech engine's lock-free callback; terminal outcomes are now
  `interaction.classified` (category + transcript + confidence),
  `interaction.unrecognized` (speech heard, no match) and
  `interaction.timeout` (`no_response`) — silence stays distinguishable
  from unrecognized speech in the event journal.
- **Director branching**: new condition fields `interaction_category`,
  `interaction_text`, `interaction_confidence`; sessions carry
  `exec_id` so stale-run events are dropped by the existing guard.
- **Studio**: Experience Designer cue editor gains a response-category
  editor (categories + phrase lists, match strategy, confidence,
  response window) and the Event transitions editor gains a
  Response-category field for `interaction.classified` transitions.
- **Example package** `docs/examples/onp-002-nice-list-verdict.json`:
  three-branch yes/no/timeout Santa choreography converging on a
  shared farewell scene.
- Detection-only sessions (no `responses` spec) are unchanged —
  `onp-001` behaves exactly as before.

## [0.9.0] — 2026-12-15

### Added — Operational Resilience & Appliance Mode

- **Runtime lifecycle journal** (`runtime/lifecycle.py`): boot records
  in `.lifecycle.json` (boot id, pid, version, cumulative `boot_count`,
  previous-run exit classification — clean vs unsupervised
  termination), a `.runtime-heartbeat` mtime refreshed every ~15s for
  hung-process detection, and a `.runtime.pid` single-instance lock.
- **Component readiness** (`runtime/readiness.py`): ordered init
  record per component (`ok|degraded|failed|skipped`); `ready` gates
  on *critical* components only — a missing ESP32, sensor or speech
  model degrades instead of blocking the mirror.
- **Network monitor** (`runtime/network.py`): NetworkManager (`nmcli`)
  polling — state, IP, SSID, signal, outage/restoration timestamps,
  offline duration, bounded transition history. Observational only
  (NM owns reconnection); an absent nmcli reports `connected=null` —
  never a false offline.
- **systemd supervision**: hardened `magicmirror-runtime.service`
  (graphical-session ordering, Wayland env, explicit venv interpreter,
  `Restart=on-failure`, crash-loop limits, graceful stop, privilege
  hardening) + new `magicmirror-black.service` — an independent black
  guard that keeps the screen black across Runtime crashes without
  touching the media surface.
- **Appliance mode** (`runtime/appliance.py`,
  `deployment/raspberry-pi/appliance.sh`): persisted development ↔
  appliance switching (`enable|disable|dev|status|logs`); appliance
  needs no keyboard, mouse or SSH during normal operation.
- **API**: `/api/v1/system/readiness`, `/api/v1/system/lifecycle`,
  `/api/v1/network/status`.
- **SHDE**: `runtime_lifecycle`, `network` and `display` (geometry
  drift → re-probe recovery) health providers; resilience events
  (`runtime_boot`, `network_offline`, `display_geometry_changed`, …)
  flow through the diag journal. Studio device client + simulator
  expose the new endpoints.

### Added — Appliance Readiness & Autonomous Recovery

- **Stable hardware ids** (`runtime/hw_ids.py`): commissioned ALSA
  devices persist as card-NAME specs (`plughw:CARD=<name>,DEV=<d>`),
  immune to USB enumeration order — card numbers reorder, names don't.
  Transient `hw:N` specs resolve through the card name at open;
  `wait_for_device` provides bounded USB-enumeration grace at boot.
- **Compositor display commissioning** (`runtime/display_commission.py`
  + `scripts/display_commission.sh`): `.display-os.json` is the single
  authoritative record for rotation/mode — verified against the probed
  compositor at every boot (before MediaEngine measures geometry),
  restored by a bounded `wlr-randr`/`xrandr` apply when it drifts, and
  persisted into `~/.config/labwc/autostart` (`# magicmirror-display`)
  so OS reboots restore it. Compositor `scale` is captured in the same
  record. `.display.json` media transforms (scale %, crop, offsets)
  stay a separate layer — no double rotation/scaling, and
  commissioned settings are never overwritten with defaults.
- **Audio commissioning**: `create_audio_engine` resolves
  `audio.output_device` to the stable `plughw:CARD=` id with a
  `device_wait_s` USB-enumeration grace; a concrete ALSA spec forces
  the libvlc `--aout=alsa` backend so device pinning actually binds
  under PipeWire/PulseAudio sessions (default routing unchanged when
  uncommissioned); an absent device falls back to `default` and emits
  `audio_output_missing` — silence degrades, never crashes.
  Single-volume-writer architecture unchanged.
- **Microphone hardening**: the arecord supervisor resolves the
  commissioned spec each (re)open — unplug/replug rediscovers the same
  hardware by card name; `resolved_device` surfaces in provider status.
- **OS-level network watchdog** (`scripts/net_watchdog.sh` +
  `magicmirror-netwatch.service`): recovery independent of Runtime —
  NM-autoconnect grace (60s) → `connection/device up` (×3, 90s
  cooldown) → radio power-cycle (×2, 300s) → wifi-device reset
  (disconnect + unmanage/manage, ≥30 min gap). Every action is scoped
  to the Wi-Fi device or radio — a healthy Ethernet link and local
  experiences are never interrupted. Never reboots, never loops
  aggressively, never touches credentials; discovers the first
  autoconnect Wi-Fi profile for portability. Persistent diagnostics
  in `netwatch.json` feed the Runtime network health card.
- **SHDE additions**: `audio` health provider (commissioned output
  resolution, mixer persistence, active players); display provider now
  reports intended-vs-actual commissioning with a
  `display_commission_mismatch` event; network provider surfaces
  watchdog state.
- **Experience readiness**: boot readiness records an `experiences`
  component — armed count + missing-asset detection; armed
  definitions restore from `.experiences.json` into dormant black —
  never auto-played.
- **Consolidated diagnostics** (`scripts/appliance_diag.sh`):
  one-command export — units, lifecycle, heartbeat, readiness/
  lifecycle/network API, display commissioning + transforms,
  aplay/arecord/pactl, nmcli, netwatch, experiences, health.db
  faults, bounded journals — to `$MM_HOME/diag-<ts>.txt`, with a
  redaction pass over the whole bundle (tokens, PSKs, passwords can
  never leak into a support file).
- **Installer hardening** (`install.sh`): snapshots config.yaml +
  all commissioned state files to `$MM_HOME/backups/install-<ts>/`
  before any change (idempotent, non-destructive); installs the
  netwatch unit; prints commissioning pointers.

### Fixed — Physical Commissioning Defects (release candidate 2)

- **Defect #003 — unrecoverable libVLC deadlock**: a native
  `libvlc_media_player_stop` call inside the executor's warm-up
  teardown (`warm_stop`) can block forever (confirmed on Pi 5 via
  SIGUSR1 thread dump); every later play queued behind it — vout never
  mapped — while API, heartbeat and health threads stayed alive and
  Studio showed a false *playing* state.
  - The media executor now has **two watchdog tiers**: the existing
    warning tier (`stall_s`, 8s) plus a **fatal tier**
    (`media.executor_fatal_s`, 25s). A native call blocked past the
    fatal bound is unrecoverable in-process, so the Runtime records
    the stall, marks the lifecycle journal
    (`media_executor_stall:<cmd>`) and self-terminates — systemd's
    `Restart=` policy brings up a clean process and the black guard
    keeps the surface dark throughout. Python threads are never used
    to interrupt blocked native calls.
  - `PB_STALLED` playback status: the tracker reports *stalled* —
    never *playing* — once the executor is dead, and a queued play
    can no longer masquerade as `starting`.
  - `play()` and `/api/v1/playback/play` now **reject** against a
    deadlocked executor (503 `media_executor_stalled`) instead of
    queueing behind a dead thread.
  - Tracker snapshot exposes `vout_mapped`; "PLAYING" is meaningful
    only after the vout actually maps.
  - **Bounded autonomous recovery** (`runtime/media_recovery.py`):
    `.media-recovery.json` persists stall history; ≥`recovery_max`
    (3) stalls inside `recovery_window_s` (1h) → a *recovery hold*
    surfaces on readiness instead of crash-looping; any `warm_*` stall
    disables boot warm-up sweeps on subsequent starts (the proven
    trigger). `media_recovery` + `media_executor` state are exposed on
    `/api/v1/system/readiness`.
- **Defect #002 — display commissioning on-Pi**: all appliance units
  now invoke shell scripts through `/usr/bin/bash` (immune to missing
  exec bits — `ExecStartPre status=203/EXEC` eliminated), all repo
  scripts carry the executable bit, and
  `scripts/display_commission.sh` auto-detects the Wayland
  (`$XDG_RUNTIME_DIR/wayland-*`, X11 fallback) session when run over
  SSH — `apply|verify|persist|status` no longer require hand-set env
  or produce null output/resolution/scale fields.

### Fixed — Physical Commissioning Defects (release candidate 3)

- **Defect #006 — black guard `/root` data path + unbounded retry**:
  `appliance.sh` derived `MM_HOME` from ambient `$HOME` — under
  `sudo` that is `/root`, so the substituted units baked
  `MM_HOME=/root/magicmirror-data` into all three services. The
  non-root black guard then failed `mkdir /root` and retried ffmpeg
  every poll cycle, flooding the journal and never producing its
  black image. The same substitution silently sent netwatch state and
  `ExecStartPre` display commissioning to `/root` too.
  - **Shared data-dir contract** (`scripts/mm_paths.sh`, sourced by
    every script): `MM_USER` ← `SUDO_USER|USER`; `MM_HOME` ← the
    *service user's* passwd home via `getent`, never ambient `$HOME`;
    `MM_MEDIA_DIR` ← `$MM_HOME/media`. Both vars remain explicitly
    overridable — externally mounted media dirs are supported and no
    path is hardcoded.
  - All three units now carry an explicit `MM_MEDIA_DIR` (the env var
    `config.py` actually reads) alongside `MM_HOME`; `appliance.sh`
    honors an existing `config.yaml media_dir` when substituting.
  - **Bounded image retries**: `ensure_image` backs off exponentially
    (≤5 min cap), logs once per state transition, and falls back to a
    `/tmp` image — plus a built-in 1×1 PNG when neither ImageMagick
    nor ffmpeg exists — so the guard still conceals the desktop with
    a broken data dir instead of crashing into a retry storm.
  - **Operational readiness surfaced**: the guard writes live state to
    `/tmp/mm-black-guard.json` (state, image in use, media dir,
    failures, last error) — read into `/system/readiness` via
    `appliance.black_guard`, `appliance.sh status` and
    `appliance_diag.sh`, which now also audits each unit's baked-in
    `Environment=` paths.
  - **Path audit corrections**: `appliance.sh` now writes
    `.appliance.json` into the media dir where the Runtime actually
    reads it (was `$MM_HOME/` — one level off); `install.sh` backs up
    `.display-os.json`/`netwatch.json` from the media dir (same bug),
    validates media-dir writability *as the service user*, and
    chowns data dirs when run under sudo.
  - `appliance.sh enable` `try-restart`s already-active units after
    rewriting unit files so upgraded definitions take effect.

### Fixed — Physical Commissioning Defects (release candidate 4)

- **Defect #005 — silent video audio under appliance mode**: rc.1's
  ALSA pinning (`--aout=alsa` + `audio_output_device_set`) was applied
  only to the AudioEngine's mixer instance — the MediaEngine's
  players created a separate `vlc.Instance` with no device pinning,
  so video audio followed the PipeWire default sink (HDMI) while the
  mixer correctly pinned the USB card. `fuser` confirmed no PCM
  playback on the commissioned device.
  - `audio_engine.resolve_output_device` now resolves the
    commissioned spec ONCE in `main.py` (merged `.audio.json`
    overrides included) and both engines consume it via
    `config.audio["resolved_output_device"]` — a single
    `device_wait_s` stall and guaranteed agreement.
  - `LibVlcBackend` forces `--aout=alsa` for a concrete
    `plughw:CARD=` spec and pins every player at creation
    (`_pin_audio_output`); a PipeWire/Pulse session can't silently
    ignore the pin. Hot-plug recovery re-pins live players via the
    executor (`_repin_audio_outputs`, queued by the audio health
    provider when the card re-enumerates).
  - Diagnostics: tracker snapshots expose `audio_output`
    (requested/resolved/aout/applied/error) and `audio_tracks` (real
    count probed on `vout`, so 'silent' ≠ 'no audio stream'); the
    audio health card adds `media_audio` + warnings for pin failure
    and 0-track clips; readiness gains an `audio_output` component;
    `appliance_diag.sh` reports PCM-device holders
    (`fuser /dev/snd/pcm*`), `/proc/asound` state and `/status`.
    Readiness is no longer asserted on config parsing alone.
  - rc.2 recovery preserved: pinning/probing are cheap
    executor-serialized calls; no blocking teardown reintroduced.
- **Black guard stale-state defect** (rc.3 observation — 'starting'
  + `runtime_alive:false` with a frozen timestamp despite a healthy
  Runtime): reporting bug, not operational. `hide_black` only ran
  `write_state` when a surface was actually up, so a healthy boot
  never left 'starting'; `runtime_alive` reported guard-surface
  liveness instead of Runtime liveness. Now: state refreshes on
  every poll (dedup bounds writes, timestamps refresh ≥30s),
  `runtime_alive` reports real Runtime liveness, and suspension is
  an explicit `suspended` state.

### Fixed — Physical Commissioning Defects (release candidate 5)

- **Defect #005 follow-up — pin reported success, still no PCM**:
  `audio_output_device_set` was called with a NULL module **before**
  `play()` — libvlc 3.0 can silently no-op there because no aout
  exists yet. Successful pinning was not reaching the live output.
  - Device selection is now applied at **three** lifecycle points:
    per-player module select `audio_output_set("alsa")` + explicit-
    module `audio_output_device_set("alsa", dev)` at creation;
    deterministic per-media options `aout=alsa` +
    `alsa-audio-device=<dev>` (binds at aout init); and a live-aout
    re-pin after `play()` and on the `playing`/`vout` events.
  - `--quiet` was suppressing the exact warnings needed ("cannot
    open ALSA device") — instance now runs `--verbose=1`
    (errors+warnings to the journal).
  - `_audio_live_probe` records the real chain: track count,
    selected track, mute, volume — a `-1` selection, mute or 0
    tracks now produce explicit warnings, so "device pinned" is no
    longer treated as proof of audible output.
  - **Isolation harness** `scripts/audio_isolation_test.sh`: bare
    libVLC playback with the production venv, device, session env
    and user — no AudioEngine/Director/warm-up/executor. Prints
    libvlc's device list, every selection step's rc, and post-play
    track/mute/volume truth. Distinguishes an underlying
    libVLC/ALSA fault from an application lifecycle defect.
- **Defect #005 — confirmed root cause (rc.6)**: the rc.5 Python path
  failed with `cannot open ALSA device "default"` — every API-level
  mechanism (`audio_output_device_set`, per-media
  `alsa-audio-device`) was silently coercing the device back to
  `default` on libvlc 3.0, while the identical `cvlc` run with
  `--alsa-audio-device=` at **instance** construction was physically
  audible. The API is only reliable for mmdevice/pulse-style aouts.
  - MediaEngine + AudioEngine now pass `--aout=alsa
    --alsa-audio-device=<resolved>` into `vlc.Instance()` — the
    verbatim proven CLI. All `audio_output_device_set` /
    `audio_output_set` calls are REMOVED from the play path (the
    reset suspect); per-media options retained as a second binding
    point; hot-plug repin downgraded to log+probe (instance config
    owns the device). `_audio_apply` gains `method:
    instance-flag` with `applied` set at construction.
  - `audio_isolation_test.sh` is now a faithful Python port of the
    proven cvlc command (device at instance construction;
    `MM_NO_VIDEO=1` for audio-only runs).
- **Defect #005 — experience audio contention (rc.7)**: the rc.6
  pin was proven but `plughw:` opens the hardware EXCLUSIVELY — the
  first aout to acquire it wins; every later stream (Experience
  ambience/music/SFX, the dual-player pool, preloads, transitions)
  failed `Device or resource busy`, and a wedged player stayed
  broken until Runtime restart.
  - **Shared ALSA dmix endpoint**: `audio.output_share` (default
    true) promotes the resolved card spec `plughw:CARD=…` →
    `plug:dmix:CARD=…` at `resolve_output_device` — software mixing
    + per-client rate/format conversion with NO asound.conf and no
    OS-level change (stock ALSA ships the `dmix` def). MediaEngine
    and AudioEngine keep the rc.6 instance-flag mechanism — it now
    targets the shared endpoint. `info["device"]` preserves the raw
    hardware id for diagnostics; hot-plug re-resolution wraps to
    the endpoint form too.
  - **PCM-fd ground truth**: `_probe_audio_tracks` now also scans
    `/proc/self/fd` for open `pcmC*D*p` handles — `playing` with
    audio tracks but zero PCM fds = aout failed to open (tracks/
    selected/volume lie — rc.5 proved it). Two consecutive zero
    readings mark the slot broken; `_exec_play` rebuilds the player
    ONCE on the next play (bounded recovery, no retry storm) and
    `audio_output.failures` counts occurrences. Health surfaces a
    "no PCM playback handle" warning — 'video playing' is no longer
    audio health evidence.
  - `audio_isolation_test.sh` gains `MM_STREAMS=N` — N concurrent
    playback processes through the configured endpoint; with
    `plug:dmix:` every stream must hold a PCM fd (the hardware
    validation for the contention fix).
- **Defect #005 — endpoint syntax correction (rc.8)**: Pi validation
  proved `plug:dmix:CARD=…` does NOT parse ('Unknown parameter
  dmix:CARD' → Unknown PCM) while native `dmix:CARD=…` opened
  cleanly and mixed two concurrent streams audibly with zero EBUSY.
  `to_shared_endpoint` now emits the native `dmix:` form; the
  `plug:` wrapper is dropped (VLC negotiates format/rate itself).
  - **Endpoint probe**: `_probe_endpoint` opens the promoted spec
    via `aplay` with ~1s of raw silence at resolution time — a bad
    endpoint reports an actionable error and falls back to direct
    access instead of silently degrading every play.
  - `dmix` caveats (Pi-validated): `snd_pcm_pause` unsupported —
    benign, libvlc-level pause still holds the decode pipeline
    (frame hold intact); no resampling — concurrent streams must
    share the established slave rate.
  - Isolation script: per-stream media files (`MM_MEDIA1..4`) so
    mixing is audibly distinguishable + the same silent aplay
    endpoint probe the runtime runs.
- **Defect #003 — warm-up wedge + failed supervised recovery
  (rc.9)**: two confirmed faults from the rc.8 boot trace.
  - **Speculative warm-up OFF by default** (`media.player_warmup:
    false`): the boot warm cycle's `warm_stop` →
    `libvlc_media_player_stop` wedged permanently before any user
    playback — it was the proven trigger, and it queued BEFORE the
    recovery journal could disable it. Seamless transitions do not
    depend on warm-up; explicit opt-in logs loudly; a prior warm_*
    stall still forces it off via the recovery journal (now
    evaluated BEFORE MediaEngine init).
  - **Fatal recovery repaired**: the watchdog now arms an
    UNCONDITIONAL `os._exit(70)` Timer (`executor_term_grace_s`,
    default 10s) at fatal declaration — BEFORE the recovery callback
    runs. rc.2–rc.8 scheduled exit AFTER bookkeeping, so a blocked
    bookkeeping call (readiness/event lock, recovery journal,
    lifecycle mark_exit) meant termination was never armed — the
    process stayed alive and systemd never restarted it. Each
    bookkeeping step is now independently logged (no silent
    swallow), and `_media_executor_fatal` exits immediately after
    bookkeeping completes; the watchdog grace is the hard backstop.
    The 503 "supervised restart in progress" is now only possible
    after the kill is actually armed.
  - **Fault-injection coverage**: real subprocess tests — wedged
    callback, clean callback, no callback — all must exit code 70;
    fatal detection inside fatal_s+grace+margin.
- **Defect #005 — mixed-rate stream silent (rc.10)**: the rc.9
  minimal repro — video + one `audio.play` MP3 cue → bells
  inaudible AND all subsequent playback silent until restart —
  was dmix slave-rate contention, NOT routing (`audio.play` does
  reach AudioEngine → its own vlc.Instance; the libvlc log lines
  that looked like MediaEngine don't distinguish instances).
  Bare `dmix:` negotiates slave rate/format at FIRST open: the
  48 kHz video aout establishes it; a concurrent 44.1 kHz MP3
  can't match → VLC resamples into drift ("Playback too early:
  down-sampling", "way too early: playing silence") → inaudible.
  The dmix shm session persists while ANY client holds it, so
  every later aout inherits contested state → silence until
  restart. **`audio.output_rate` (default 48000) pins `RATE=` in
  the endpoint spec** (`dmix:CARD=…,DEV=0,RATE=48000`) — every
  client presents identical params and VLC's own resampler
  handles mixed sources; still zero OS-level ALSA config. Honest
  reporting added: AudioEngine snapshot now exposes `pcm_fds` and
  the health card warns when instances are 'playing' with zero
  PCM handles (a drifted stream still reports 'Ended').

### Added — Production Reports (Experience Designer)

- **Printable reports** from any draft or published definition —
  Creative Storyboard (per-scene panel: representative video frame,
  synopsis/intent, character/location, dialogue, est. duration, guest
  interaction, exits, lighting/sound direction, ruled annotation
  lines), Script & Dialogue (continuous production script — dialogue
  vs stage direction, guest prompts, expected responses, alternates,
  fallback dialogue, branches) and Technical Cue Sheet (cue ids,
  actions, triggers, asset name+version, durations, buses/zones,
  required/on-failure, transitions, missing-asset warnings).
- **Experience Flow diagram**: automatically generated, loop-safe
  SVG — entry, sequential/event/conditional/branch/random/timeout
  edges, COMPLETED/ABORTED terminals — embedded in every report.
- **Creative metadata**: optional scene keys (`synopsis`, `intent`,
  `dialogue`, `character`, `location`, `production_notes`, `thumb_ts`)
  and cue params (`line`, `alt_lines`, `prompt`, `expects`,
  `fallback_line`) — backward-compatible and preserved through package
  export/import. Missing dialogue is marked "not recorded", never
  invented.
- **Thumbnails**: browser-side `<video>`+canvas frame grab at
  `thumb_ts` (default ~30% in) — no ffmpeg dependency; a per-panel
  scrubber saves the chosen frame to the draft. Deployed-only assets
  render a placeholder; reports never transfer media.
- **Print/PDF**: `@page` US Letter/A4, ink-friendly grayscale, compact
  vs annotation layouts, `break-inside:avoid` panel integrity, fixed
  footer with name/version/date — browser Print → Save as PDF.
- Studio routes: `/experiences/<id>/report` (printable) +
  `/experiences/api/<id>/report` (JSON model); Designer header gains a
  **Reports…** menu.

## [0.8.0] — 2026-12-08

### Added — Speech Recognition & Voice Activation (Vosk, offline)

- **Speech Recognition Engine** (`runtime/speech/`): pluggable offline
  ASR — `VoskProvider` (optional `vosk` dep, ARM64 Pi wheels, worker-
  thread processing with constrained-grammar support while armed),
  `SimulatedSpeechProvider` (scripted transcripts for tests + the
  Studio lab) and `provider: auto` (Vosk for physical mics, simulated
  for simulated ones). A missing package or model reports unavailable
  — it never fails Runtime startup.
- **One microphone, no second capture process**: the engine taps raw
  16 kHz PCM off the GIE's existing `arecord` stream via a new
  `AudioInputProvider.on_pcm` tap — VAD and ASR share one capture.
- **Operating modes**: disabled | monitor (transcribe-only
  diagnostics) | armed (activation rules) | interaction (reserved) |
  suspended — all Runtime-controlled and Studio-observable.
- **Voice activation rules** (`runtime/speech/rules.py`): declarative
  JSON — primary + alternative phrases, exact | contains | fuzzy
  matching on normalized text, `confidence_min`, `cooldown_s`,
  `required_state`, `allow_partial` (default off), `scene_id`,
  `priority`, `experience_id`. Bundled "Santa Summoning" rule targets
  Operation North Pole (`onp-001`) from DORMANT.
- **Experience Director integration**: a matched, eligible phrase
  publishes `speech.activation.matched` then runs the normal
  `director.start(experience_id, scene_id)` path — never bypassing
  orchestration. Global + per-rule cooldowns and state gating prevent
  duplicate/overlapping activations; every attempt lands in the
  activation journal (outcome + rejection reason).
- **Self-trigger prevention**: recognition inhibits while the mirror
  speaks — playback active, experience running, the `settle_ms`
  post-playback window, maintenance, operator suspend — and the
  recognizer buffer resets on every inhibition edge so the
  character's own dialogue can't produce a delayed match.
- **Health + diagnostics**: `SpeechHealthProvider` (subsystem
  `speech`) reports provider/model state, mic feed, queue depth,
  latency, counters and inhibition reason; simulated is labeled end
  to end. `scripts/speech_diag.py` is a standalone arecord→vosk chain
  check for commissioning.
- **Runtime API**: `/api/v1/speech/{status,config,models,mode,rules,
  rules/{id},test,control,simulate,journal}` under bearer auth;
  config + rules persist to `<media_dir>/.speech.json` and are
  validated on load.
- **Studio — Voice Recognition lab**: Interaction Lab gains mode
  chips, live transcript (partial/final/confidence/latency), rules
  editor, Test match dry-run (per-rule verdicts + eligibility
  reasons), simulated feed controls and the activation journal.
- **Deployment**: `deployment/raspberry-pi/install-vosk.sh`
  provisions the vosk wheel + small English model into
  `$MM_HOME/models` (the only networked step); `install.sh` offers it
  and writes the `speech:` config block. See `docs/commissioning.md`
  §v0.8 for the 20-attempt controlled activation checklist.

### Events

`speech.started` · `speech.ended` · `speech.recognition.partial` ·
`speech.recognition.final` · `speech.activation.matched` ·
`speech.activation.rejected` · `speech.recognition.error` ·
`speech.mode_changed` · `speech.inhibited` · `speech.resumed`

### Regression tests — +66 (641 total)

Normalization · exact/contains/fuzzy matching · rule validation +
dedup · provider lifecycle + simulated callbacks · auto provider
selection · missing-vosk/model handling · model discovery · PCM tap
wiring · disabled frame drops · monitor/armed mode semantics ·
mode-change validation + events + buffer reset · partial-vs-final
activation · duplicate prevention via cooldowns · re-arm after
cooldown · required_state gating · confidence gate · Director
rejection journaling · playback/experience/maintenance/suspend
inhibition + settling window · grammar push on arm/disarm · test-match
dry-run · journal shape/limits/clear · persistence round-trip ·
`/speech/*` API contracts (auth, validation, CRUD, simulate, journal) ·
health provider record.

## [0.7.5] — 2026-12-10

### Fixed — Sprint 7B architectural consolidation (audio + persistence)

- **Dialogue video no longer ducks itself.** A `dialogue:true` media
  cue raises `audio.duck_hold` — but the duck policy's target list
  includes `character_media`, so the clip's own embedded audio was
  attenuated ~60% for its entire duration (≈48% → ≈19% player volume).
  Dashboard playback, which raises no hold, sounded ~2.5× louder on
  the same asset — the "barely audible in experiences" commissioning
  defect. Duck holds now carry their **source bus**
  (`duck_hold(key, bus=...)`); a source ducks every configured target
  *except* its own bus. Legitimate cross-bus ducking is preserved:
  a `character_voice` instance still ducks the media bed, and a
  `character_media`-sourced hold still ducks ambience/music/sfx.
  Holds with no bus remain anonymous operator sources that duck all
  targets (unchanged semantics).
- **Duck holds can no longer leak.** A cue that failed after dispatch
  never had `sub.cancel` invoked — its hold lived for the rest of the
  run. `_fail_cue` now calls `sub.cancel`, and `MediaSubsystem.
  safe_state` releases all holds (`duck_release_all`), covering
  completion, cancellation, failure, abort and e-stop paths.
- **Single writer to player volume.** `POST /api/v1/playback/volume`
  previously wrote the VLC level directly, fighting the mixer's
  `media_volume_cb` pushes (whichever ran last won). It now writes the
  `character_media` bus level through the AudioEngine — the same
  contract Audio Lab and directed cues use — so effective output is
  `master × bus × duck` under every path. Response adds `level`
  (requested) and `effective` (applied) fields. Both seamless player
  slots continue to inherit the mixer level via the existing
  `set_volume` fan-out. **Behavior note:** the endpoint now expresses
  bus level — a requested value resolves through the master gain, so
  commissioned masters below 100 yield lower effective output for the
  same slider value.
- **Mixer + interaction config persist across restarts.** Mixer state
  (master, per-bus volume/mute/solo, duck policy) saves to
  `<media_dir>/.audio.json` on every operator write and is restored at
  boot, beating the `config.yaml` `audio:` seed. Interaction config
  (`sensitivity`, EOS margins, timeouts, device) saves to
  `.interaction.json` on `POST /interaction/config` and is validated
  on load — corrupt or out-of-bounds files fall back to deterministic
  defaults with a warning, never silently resetting commissioned
  values. Cue/preset/experience-scoped mixer changes pass
  `persist=False`, so transient orchestration can't overwrite saved
  commissioning state.
- **Studio shows device truth.** `/audio/status` gains `persisted`
  and `duck_holds` fields; Audio Lab now badges mixer state
  "saved on device" vs "session only", distinguishing Studio-local
  presets from active Runtime settings.

### Regression tests — +17 (575 total)

Source-bus exemption + background duck/restore · cross-bus voice→media
ducking preserved · overlapping holds resolve correctly ·
`duck_release_all` · cue→hold bus marking + cancel/safe-state release ·
`_fail_cue` releases resources · mixer persist callback + transient
(non-persisted) writes · bus seed/restore incl. invalid-value defaults ·
`/playback/volume` mixer routing + `.audio.json` write ·
`.interaction.json` round-trip across "restart" + corrupt/invalid file
fallback.

## [0.7.4] — 2026-12-10

### Fixed — Farewell clip skipped + cold-run transition flash

- **Stale terminal events can no longer corrupt an arming play**
  (the Farewell skip). Legacy single-slot `play()` queues the outgoing
  player's `stop()` immediately before `_exec_play` on the same slot —
  the dying player's `Stopped`/`Ended`/`Paused` arrived after `play()`
  had already marked the tracker `starting`, and `_evt` let it write
  `stopped` over the new clip's status. `MediaSubsystem.is_done` read
  that as cue completion → `all_cues_done` → scene `next` → recovery's
  `media.black` killed the launch mid-arm. `paused`/`stopped`/`ended`
  received while the tracker is `received`/`validated`/`starting` are
  now dropped — a clip that never reached `active` cannot itself have
  stopped or ended (same principle as the wrong-slot drop in
  `_evt_for`). The phantom downstream `playback_stopped` event is
  suppressed along with the tracker write.
- **Cold-start black flash (first execution after boot).** The
  persistent underlay serves dormant black on its own instance, so
  content players never decoded before the first real clip: slot 1
  was created lazily mid-transition, and the first play paid full
  codec/vout-init inside the handoff window. Fix: both player slots
  are created at init, and `warm_players()` decodes+maps the black
  frame once per slot at boot (filtered events, 8s sweep failsafe,
  re-arm guard so a stale warm-stop can't kill a live play).
- **Swap commit now waits for the incoming frame.** `MediaPlayerPlaying`
  fires at media start — potentially seconds ahead of the first mapped
  frame on a cold decode — so committing there released the outgoing
  frame into a still-decoding gap. Commit now fires on `vout` (first
  mapped frame); `playing` arms a bounded `MEDIA_SWAP_VOUT_GRACE_S`
  (0.8s) fallback for platforms that never emit `vout`.
- **Deploy-time canvas prebake.** `POST /assets/upload` now warms the
  uploaded asset's baked canvas (no-op outside `positioning_mode:
  bake`) so a first-play transcode can't stall `starting` past a scene
  timeout; `prebake_canvases` merges concurrent calls into the
  in-flight run instead of dropping them.
- **Cold-vs-warm trace instrumentation**: `exec_play armed slot=N in
  Mms`, `player warm-up: slot N mapped in Mms`, and swap-commit reason
  (`vout mapped` / `vout grace expired` / `swap timeout`) — timestamped
  in runtime.log for commissioning comparison.
- **Tests**: stale stopped/ended/paused drop vs legit transitions;
  warm-up decodes both slots without touching the tracker; stale
  warm-stop can't kill a re-armed slot; commit-on-vout + grace
  fallback; and a full-stack director regression — reveal→farewell→
  recovery with the outgoing clip's dying `Stopped` fired mid-arm over
  5 consecutive runs (558 tests total).

## [0.7.3] — 2026-12-09

### Fixed — Experience Package scene reference integrity

- **Scene reference canonicalization.** `analyze_package` now resolves
  every transition reference to a canonical scene id before
  choreography validation: `entry_scene`, scene `next`, conditional
  `transitions[].to_scene`, `timeout_behavior: "scene:<id>"`, and cue
  params (`control.transition.to_scene`, `control.branch.then/else
  .to_scene`, `control.random.options`). Exact ids pass through;
  case-variant ids and unique display names are rewritten with an
  import warning; ambiguous names are rejected with an actionable
  error; unresolved refs still fail validation as before.
- **`POST /experiences/api/<id>/repair-scene-refs`** — non-destructive
  repair for definitions already persisted with name/case refs (e.g.
  via the raw definition PUT, which stores then validates). Rewrites
  only unambiguous refs, reports `rewrites`/`ambiguous`/`missing`,
  and re-validates.
- **Import confirm defense:** rejects a staged preview whose analysis
  carried errors or produced no definition.
- **`PUT /api/<id>/definition` now canonicalizes** scene refs before
  storing (same resolution as import — `canonicalized`/`ambiguous` in
  the response) — the write path that could persist name refs is
  closed at source. Validation still runs and reports, and invalid
  drafts remain editable-but-unpublishable.
- **Draft/publish boundary hardened.** `POST /api/<id>/deploy` and
  `/execute` for directed experiences no longer push the draft: deploy
  sends the **published** compiled definition via
  `/experiences/definition` (validated again in `director.deploy`),
  execute deploys-if-needed + `director_start`s it; both refuse when
  nothing is published. Sequence experiences keep the legacy path.
  Failed adapter results (`ok:false`) are surfaced as errors instead
  of being reported as success.
- **Asset browser opens above the cue editor.** Both Experience Lab
  dialogs shared `.modal-back` (`z-index:200`), so the picker's DOM
  position under the cue modal left it unreachable — ONP authoring
  blocked. `#assetModal` now carries `.nested` (`z-index:210`), the
  host dialog is set `inert` while the picker is open (pointer/Tab
  can't reach it), focus moves into the picker and restores to the
  invoking control on close, Esc/backdrop-click cancels without
  touching cue state, and all preview `<video>`/`<audio>` elements are
  paused and cleared on close. Audited other Studio pages — only the
  Lab nests modals.
- **Media Library deployment status now reads the runtime index.**
  The library badged `MediaAsset.sync_state` — meta-sync bookkeeping
  that file transfer never touched — so 8 of 9 deployed assets showed
  nothing while the Control Center (which queries `adapter.assets()`)
  correctly reported 9/9. `/media/api` now returns per-asset
  `deployed: true|false|null` from the same authoritative runtime
  index (null + an "unreachable" notice when offline — never a false
  "not deployed"), and `api_transfer` marks `sync_state='synced'` on
  the checksum-verified upload ack. Badges: `deployed` /
  `not deployed` / `sync pending` (meta drift stays orthogonal).

## [0.7.2] — 2026-12-08

### Fixed — GIE live commissioning defects (Pi 5)

- **Detection margin retuned.** Sensitivity now maps to a 20→2 dB
  margin above ambient (was 30→5): at 60% the threshold sits at
  ambient+9.2 dB (−32.3 dBFS on the commissioned rig), so normal
  speech at −29 dBFS detects while TV background at −34 dBFS does not.
  `update_config` applies sensitivity immediately and returns a
  `readback` block (threshold/margin/ambient/device) so Studio shows
  the applied values, not intent.
- **Capture device enumeration broken in Studio.** Interaction routes
  read `devices`/`events` off the API envelope instead of `data` —
  always empty. Routes now unwrap `data` consistently.
- **Stable ALSA identifiers.** `arecord -l` enumeration now emits
  `plughw:CARD=<name>,DEV=<n>` as the primary id (survives card
  re-enumeration across reboots/unplugs); numeric `hw:X,Y` kept as
  `hw_id` for diagnostics.
- **Honest capture health.** `capturing` is no longer just "opened":
  for arecord it requires an open session AND a live subprocess AND
  frames flowing (stall >3 s fails). A defunct arecord can never
  report healthy capture again. Status exposes `proc_alive` and
  `frame_age_s`.

### Added — Interaction Lab instrumentation

- `margin_db` config: explicit detection margin in dB above ambient,
  overriding the sensitivity-derived value (0–30, validated; null
  restores derived). `margin_db` + `margin_source` in provider status.
- Rolling 30 s level history (600×50 ms frames, stats only — no raw
  audio), `peak_dbfs` over the window, and a canvas chart in the Lab:
  level trace, speech-frame markers, ambient + threshold + peak
  reference lines.
- Level row now shows speaking/listening badges, live margin, and the
  full ambient+margin→threshold equation.

## [0.7.1] — 2026-12-07

### Added — Experience Packages (import/export)

- **`shared/experience_package.py`**: versioned portable format
  (`magicmirror/experience-package` v1.0.0) wrapping the draft
  directed definition + metadata, character reference, advisory asset
  manifest (logical asset_id/clip/category refs — never paths),
  capability requirements and production notes. Schema validation,
  choreography validation via `validate_definition`, asset resolution
  (id → name fallback with reference rewriting), unsupported-capability
  and unresolved-dependency detection.
- **Import** (`POST /experiences/api/package/import` + `/confirm`):
  two-phase — stage validates and previews (summary, warnings,
  unresolved deps, conflicts) writing nothing; confirm is
  transactional and always lands an unpublished draft. Conflict modes:
  import as new / replace existing draft / cancel; published targets
  refuse revision (409). Unresolved deps are flagged
  `_import_unresolved` on the draft and **block publish** — re-verified
  at publish time so late-arriving assets unblock cleanly.
- **Export** (`GET /experiences/api/<id>/export`, `?which=published`):
  portable `.mmpkg.json` download — no credentials, device ids or
  machine paths.
- **Studio UI**: Experience Lab header gains Import Package + Schema +
  Authoring Guide downloads; per-card Export link; preview panel with
  conflict resolution.
- **Docs**: `docs/experience-package-format.md` (full authoring guide —
  cue/transition/event reference, listening pattern, asset
  resolution), `docs/schema/experience-package.schema.json`,
  `docs/examples/minimal-package.json` + `onp-001-nice-list-check.json`
  (ONP reference with intentionally-unresolved production assets).
- 18 new tests; no hardware touched at any point in import.

## [0.7.0] — 2026-12-07

### Added — Guest Interaction Engine (Sprint 7)

- **`runtime/interaction/`**: engine (session state machine
  idle→armed→listening→speech_active→end_of_speech_candidate→
  response_complete/timeout/cancelled/error), provider abstraction,
  SimulatedMicProvider (scripted + `feed()` deterministic primitive)
  and ArecordMicProvider (ALSA `arecord` subprocess + RMS-energy VAD —
  zero Python deps, device enumeration via `arecord -l`, supervisor
  with disconnect/reconnect backoff).
- **Playback-echo suppression**: arms hold until media/audio playback
  is quiescent + `suppress_ms` — character dialogue can't trigger its
  own detector. No libVLC calls anywhere in the engine.
- **Contract v1.0.0**: `interaction.arm|await|cancel` cues,
  `interaction.*` events (armed/listening/speech_started/speech_ended/
  response_complete/timeout/cancelled/error), `microphone` resource,
  `interaction_state`/`interaction_result` condition fields;
  subsystems may contribute condition context via `cond_ctx()`.
- **`InteractionSubsystem`** adapter (arm→ack, await→completes on
  session terminal, cancel; scene-exit + abort/departure cancellation
  via existing cue teardown).
- **API**: `/interaction/status|devices|config|arm|cancel|calibrate|
  simulate` (simulate = simulated provider only).
- **Studio Interaction Lab** (`/interaction/`): device picker, state
  chips, live dBFS meter, device select, ambient calibration,
  detection tuning, arm/cancel, simulation controls, event journal.
- **Health**: `interaction` diagnostic provider — device/capture
  status, ambient/threshold, last-capture age, config validity;
  physical provider reports UNCOMMISSIONED until first capture.
- **Simulated runtime** hosts the real engine on the sim provider —
  Studio rehearsals exercise the shipped state machine.
- **ONP seed rev 3**: question → arm + looping listening clip →
  response→Tinsel call→Nice List reveal / timeout→graceful
  no-response; uses free-form media categories (configurable asset
  references, no filenames).
- Config validation (`validate_interaction_config`) with bounds;
  commissioning defaults per spec (300ms/1.5s/10s/30s).
- Privacy: no raw guest audio is persisted anywhere — RMS statistics
  only, discarded per chunk.
- Physical mic commissioning pending Pi hardware (ALSA `arecord`,
  `hw:CARD,DEV` selection, ambient calibration via Interaction Lab).

## [0.6.11] — 2026-12-07

### Fixed — display config persistence (bake→filter revert)

- **Root cause**: Studio's `POST /devices/api/<id>/display` validated
  the payload standalone — `validate_display_config` fills every
  missing key with `DISPLAY_DEFAULTS`, so any partial POST (e.g. only
  `seamless_transitions`) silently injected
  `positioning_mode: "filter"`, saved it to the device record and
  pushed it live. Compounding it, the Display page merged
  `saved` OVER `runtime.configured` on load — a stale DB value showed
  instead of the active runtime config, so the next Apply pushed the
  stale mode back.
- Studio save now merges the payload over the stored device config
  before validating — partial saves (toggles, single-field updates,
  scripts) can never reset positioning, offsets or calibration.
- After a successful runtime push, Studio stores what the runtime
  reports as `configured` — the saved copy mirrors live truth.
- The Display page loads `runtime.configured` over `saved` when the
  device is reachable — Studio reflects the ACTIVE config (saved is
  fallback for unreachable devices).
- Runtime `set_display_config` already merged over stored config;
  `.display.json` round-trips are unchanged — selected modes survive
  restarts and upgrades.

### Changed — baked canvas is the new-config default

- `DISPLAY_DEFAULTS.positioning_mode` is now `"bake"` — new Pi Runtime
  configs get deterministic canvas positioning (immune to VLC
  filter-chain issues, the physically validated path). Configs that
  explicitly stored `"filter"` keep it — stored values always win.

### Added — canvas pre-bake (`POST /display/prebake`)

- `MediaEngine.prebake_canvases(assets)` warms the `.canvas` cache for
  deployed assets under the current geometry on a daemon thread — the
  per-asset first-play ffmpeg transcode moves to deploy time so
  seamless runs don't glitch on a cold bake. Pure ffmpeg
  (`run_bake_sync`) — no libvlc, safe alongside playback; progress in
  `display_status()["prebake"]`. Optional `{"assets": [ids]}` limits
  the set; cache-hit assets are skipped.

### Tests

- 7 new: partial Studio save preserves mode/offsets (the revert shape);
  runtime merge preserves calibration on seamless toggle;
  `.display.json` reload restores explicit mode; saved mirrors runtime
  `configured` after push; bake default for fresh configs; prebake
  warms + cache-hits; prebake honest no-op in filter mode.
- Suite 478.

## [0.6.10] — 2026-12-07

### Architecture — single executor owns all content-player libVLC ops

Physical v0.6.9 failure: the event dispatcher wedged inside
`libvlc_media_player_stop()` (the swap commit releasing the paused,
held outgoing player — a known libvlc 3.0 hang), and an HTTP request
thread backed up behind it in `libvlc_media_player_set_media()`.
Symptom-level fixes cannot contain a native call that never returns —
the wedge just moves to whichever thread calls libvlc. v0.6.10 makes
native-call wedging a *contained* failure instead of a cascade:

- **`_VlcExecutor`** (`media-vlc-executor` thread) is the only thread
  allowed to touch content `media_player`s: create, `set_media`,
  `play`, `stop`, `set_pause`, `release`, swap commits, volume,
  fullscreen, geometry, underlay. Request threads, the director, the
  event dispatcher, and timers only *submit* closures — they can never
  block inside libvlc.
- **Bounded `PriorityQueue` (64)** — `stop`/`release`/`swap_commit` are
  CONTROL priority (preempt queued plays), plays/geometry/volume are
  NORMAL. A full queue rejects honestly instead of accumulating blocked
  callers (the v0.6.9 shape: 49 wedged HTTP threads).
- **Independent watchdog** (`media-vlc-watchdog`) reports stalls >8 s
  as `media_executor_stall` events + `executor.in_flight` in
  `playback_status` — a wedged native call is visible, not silent.
  Blocked native calls cannot be cancelled from Python; honest
  rejection + stall reporting is the containment. Process isolation is
  documented as the deferred real cure.
- **Unpause-before-stop** — `player.stop()` on a paused input is the
  libvlc hang that wedged the v0.6.9 dispatcher. Every stop path
  (`_stop_player`) now `set_pause(0)` first.
- **Playback planning split** — `_media_spec()` computes all media
  options + positioning decisions in pure Python on the caller thread;
  the executor only executes the spec. No native calls outside the
  executor thread.
- **Idempotent black** — `black()` on an already-black surface
  acknowledges without another media cycle; with the persistent
  underlay, black = stop content (underlay exposed), no black-png
  player churn. `MediaEngine.black()`→`backend.stop()` now returns
  immediately — the v0.6.9 `go_dormant`→`set_media` wedge cannot recur.
- The libvlc→dispatcher event queue (v0.6.7) is unchanged: callbacks
  still never block; the dispatcher only delivers events + submits
  executor commands.

### Changed — seamless defaults OFF pending commissioning

- `display.seamless_transitions` now defaults to **false** — the
  physically validated v0.6.7 single-player semantics are the baseline
  until seamless passes the Pi 5 acceptance runs (Studio → Display →
  Transitions to opt in). The dual-player/hold code path is preserved
  and exercised by tests but no longer default-on.

### Tests

- 3 new containment tests: permanently blocked `stop()` and
  `set_media()` leave request threads sub-second, status cached-serving,
  watchdog reporting `media_executor_stall`, control paths bounded;
  full-queue rejection is honest.
- Updated for async execution: play/stop/geometry/underlay asserts
  drain the executor; swap-commit asserts verify it runs on the
  `media-vlc-executor` thread, never the libvlc callback thread.
- Suite 471.

## [0.6.9] — 2026-12-06

### Fixed — status endpoints must never touch libvlc (physical wedge)

- **Physical failure**: 49 HTTP threads accumulated blocked inside
  `libvlc_media_player_get_time()` — `playback_status()` called it on
  every Studio status poll. A native player/input lock held by the held
  or transitioning input wedges `get_time`; worse, the same lock backs
  up `stop`/`set_media`/`play`, cascading `_play_lock` →
  `director._lock` → total unresponsiveness. The native-level detail
  (paused-hold input vs. swap) cannot be proven from Python — the fix
  removes the entire class: **request threads never call libvlc**.
- `LibVlcBackend.tracker_position()` now serves the event-cached
  `position_ms`/`duration_ms` from the playback tracker — `time`/
  `length` events already keep it realtime. `playback_status()`,
  `is_done`, and every status/diagnostic endpoint are now libvlc-free.
- `set_volume` enqueues `audio_set_volume` on the dispatcher
  (`__volume__`) — audio mixer and `/audio/volume` request threads no
  longer make native calls. `reapply_geometry`'s `set_fullscreen`
  likewise queues (`__fullscreen__`).
- Geometry application is single-flight: `_schedule_geometry` no longer
  spawns a timer per event, capping timer-thread accumulation when a
  native vout call wedges.
- `play`/`stop`/`black` remain synchronous control operations — they
  can still block on a wedged player, but that no longer cascades into
  the status surface or the director's lock during `is_done`.

### Added — seamless fallback switch

- `display.seamless_transitions` (default `true`, validated + persisted
  + Studio Display selector): `false` restores the physically validated
  v0.6.7 semantics — single player, upfront `stop()`, no frame hold —
  without a redeploy.

### Tests

- 4 new: `tracker_position` returns instantly with `get_time`/
  `get_length` permanently blocked; concurrent polling during repeated
  swaps; `set_volume` dispatcher delivery; seamless-off legacy path.
- Suite 468.

## [0.6.8] — 2026-12-06

### Fixed — seamless media transitions (physical black flash)

- **Root cause**: every clip boundary destroyed the content vout — the
  chain was `ended` → auto-black `media` → `stop()` → `set_media` →
  `play()`, each `stop()` unmapping the video window and each `play()`
  re-mapping it. The persistent underlay correctly covered the desktop,
  but that meant **every transition painted black** for the whole
  stop→decode→map window, doubled by the inserted black-frame cycle.
- **Dual-player handoff**: `LibVlcBackend` now alternates two
  `media_player` slots. `play()` no longer stops the outgoing player —
  its window (held final frame, or mid-play on a manual cut) stays
  mapped until the incoming player's `vout`/`playing` event fires (its
  first decoded frame maps ON TOP — the same newer-fullscreen-on-top
  compositor property the underlay relies on), then the outgoing player
  is released. A `MEDIA_SWAP_TIMEOUT_S` failsafe releases it if the
  vout never maps. Stale-slot events are dropped so a dying player
  can't corrupt the incoming clip's tracker.
- **End-of-clip frame hold**: 450 ms before EOF (`MEDIA_END_HOLD_EARLY_MS`)
  the dispatcher pauses the player — the vout keeps the final frame on
  screen while the tracker reports `completed` and the normal `ended`
  delivery runs (cue completion, `playback_completed`, director
  advance). `set_pause` runs on the dispatcher thread, never on the
  libvlc event thread; the commit stop likewise queues as `__swap__`.
- **Deferred return-to-black**: while a frame is held, `MediaEngine`
  defers the auto-black surface by `MEDIA_END_HOLD_S` (1.5 s) via a
  generation-guarded timer — a follow-up `play()` cancels it; expiry
  restores the safe black state (v0.6.1 contract preserved). The gen
  check re-verifies under `_play_lock` so black can never paint over a
  clip that already started. `end_black=False` holds are indefinite —
  the animation engine's "hold" semantic now actually holds pixels.
- Manual stop/black/maintenance release stop BOTH players; volume,
  fullscreen, geometry, bake and internal-frame paths all operate on
  the active slot (internal frames commit their swap too). Bake
  transcode latency is bridged by the hold; a cache-miss longer than
  the hold window degrades to a deferred-black transition.

### Tests

- 9 new: outgoing-held-until-incoming-maps, swap-timeout failsafe,
  stale-slot event filtering, hold pause/completion/`ended` delivery,
  loop no-hold, paused-event guard, dual-player stop, deferred-black
  generation semantics, off-event-thread commit proof.
- Suite 464.

## [0.6.7] — 2026-12-06

### Fixed — Experience Director / LibVLC deadlock (physical freeze)

- **Root cause (circular lock wait)**: libvlc 3.0 invokes media_player
  event callbacks **on the emitting input/vout thread**. `LibVlcBackend._evt`
  fanned out synchronously to `director.handle_event` → `director._lock`.
  Meanwhile the director loop held `_lock` inside `sub.execute` →
  `media.play` → `player.stop()`, which waits for that very input thread
  to quiesce. Two-way deadlock: the `ended` event died mid-delivery (no
  `playback_completed`), the vout froze on the last frame, and
  `snapshot()` → `_lock` hung the Execution Monitor HTTP request —
  exactly matching the physical Pi symptoms (alive, low CPU, monitor
  timeout, frozen Santa frame).
- `LibVlcBackend._evt` now only does cheap inline tracker updates and
  enqueues `(name, snapshot)` onto a `queue.Queue`; a daemon
  `media-engine-events` dispatcher thread delivers events to
  `_on_event` in FIFO order. libvlc callback threads can never block on
  runtime locks — the circular wait cannot form. Tracker updates stay
  inline so `playback_status`/`is_done` remain realtime.
- `ExperienceDirector.snapshot()` is now non-blocking: subsystem
  availability is probed outside the lock and the exec-state read uses
  a bounded acquire (`wait_s`, default 0.75 s) — a contended director
  returns a `{"state": "busy"}` snapshot instead of hanging the
  Execution Monitor request.

### Added — deadlock forensics

- `runtime.main` registers `faulthandler` on `SIGUSR1` (POSIX):
  `kill -USR1 <pid>` dumps every Python thread's stack to journald —
  zero-dependency thread capture on the Pi before any restart.

### Tests — concurrency suite

- `_evt` returns in <0.5 s even when `_on_event` is wedged (the
  callback-nonblocking invariant), and queued events deliver FIFO.
- `snapshot()` returns a busy snapshot under `_lock` contention.
- Concurrent `snapshot()`/`playback_status()` polling during a live
  two-scene run; a foreign-thread `handle_event` mid-run; five
  consecutive two-clip executions — all complete cleanly.
- Suite 455.

## [0.6.6] — 2026-12-05

### Fixed — Experience Director sequencing (Operation North Pole)

- **Root cause**: `MediaSubsystem.execute` routed `media.play` and
  `media.play_category` cues through `Runtime.play_media`/`play_category`,
  which unconditionally call `director.abort("manual ... superseded")` —
  the manual-override path. Every director-owned playback killed the
  experience that issued it: the first clip played (the abort is
  synchronous before the trigger) but the run was already dead, so
  nothing advanced to the next cue/scene.
- `play_media`/`play_category` now take `internal=`; MediaSubsystem
  passes `internal=True` — orchestrated plays still suspend the
  animation engine and stop sequences (auto-drivers must yield the
  surface) but skip the abort. External/operator calls keep the
  default `internal=False` and still supersede a running experience —
  manual override preserved verbatim.
- E2E regressions on the real Runtime + real MediaSubsystem (Null
  backend): a two-scene experience with consecutive `play_category`
  cues now runs to `experience_completed` with both clips played, and
  a manual `play_category` during an active run still produces
  `experience_aborted`.
- Suite 449.

## [0.6.5] — 2026-12-05

### Changed — dynamic offset limits

- The fixed ±500 px offset cap is replaced by dynamic per-axis limits:
  `offset_x` may span ±display-width and `offset_y` ±display-height of
  the logical display — e.g. ±1080/±1920 on the 1080×1920 portrait
  mirror. Content-visibility clamping (≥1px kept) is unchanged.
- Applies everywhere offsets are handled: runtime API validation
  (`display.offset_limits`, used by `validate_display_config`), Studio
  sliders/numeric inputs/nudge bounds (set from detected dims on page
  load), Studio-side validation, persisted `.display.json`, the VLC
  canvas filter and the ffmpeg baked-canvas path.
- Resolution changes land before offset validation — a payload carrying
  a new resolution plus wide offsets clamps against the new dims.
- Unknown-dimension fallback is now a wide sanity bound (±8192), so
  detection failures never silently restrict calibration.
- Tests: dynamic-limit validation, engine API boundary, same-request
  resolution+offset, fallback bounds; suite green.

## [0.6.4] — 2026-12-05

### Fixed — display positioning validation failure (physical Pi 5)

v0.6.3's canvas-filter approach passed all geometry tests but produced
no visible movement on the physical mirror. Root cause could not be
confirmed without hardware evidence (two candidates: video dimensions
absent → filter never attached but still reported "applied"; or VLC's
`video-filter` chain being silently dropped on the Pi's decode/vout
path). This release removes both failure surfaces:

- **Runtime-side ffprobe fallback**: video dimensions are now probed on
  the Runtime itself when asset meta lacks width/height (assets uploaded
  while Studio had no ffprobe) — offsets can no longer be silently
  skipped for unprobed MP4s. (`dim_source` now reports meta/ffprobe/ihdr.)
- **`positioning_mode` display setting**: `"filter"` (existing VLC
  video-filter canvas) or `"bake"` — ffmpeg pre-renders each clip onto a
  display-resolution black canvas, cached per asset+geometry. The baked
  file needs no VLC filters at all, so positioning cannot be dropped by
  the decode/vout path. Works identically on libvlc and cvlc backends
  (gives cvlc offset support it never had), preserves audio for the
  mixer, and never touches original assets. First play per
  asset+geometry transcodes asynchronously; cached plays are instant.
- **Internal frames fixed**: black surface / test pattern no longer
  carry calibration filters (a stray bake of `.black.png` would have
  stalled the surface).
- **Play-time dims leak fixed**: the previous clip's vout size is no
  longer usable as source dims for the new media.
- **Diagnostics**: `last_geometry` reports `positioning`
  (filter/bake), `dim_source`, `offsets_skipped` (now also carries bake
  failures — a failed bake falls back to the original clip with an
  honest diagnostic, never a hard error).
- **Standalone diagnostic**: `scripts/display_diagnostics.sh` runs a
  timed A/B/C/D/E sequence on the Pi (baseline → VLC filter → SW decode
  → ffmpeg-baked → verbose chain verdict) proving which mechanism
  works, with a shareable log.
- Tests: 15 new (bake spec/argv, ffprobe fallback, internal guard,
  async bake flow, failure fallback, config validation); suite 444.

## [0.6.3] — 2026-12-05

### Fixed — display geometry & content positioning (Pi 5 commissioning)

- **Root cause**: offsets were realized by *doubling* a single-side
  `croppadd` pad and relying on VLC re-centering the padded frame —
  a heuristic that changed effective scale, could not handle the crop
  needed when content pushes past the canvas edge, silently skipped
  whenever video dimensions were unknown (unprobed meta = empty
  width/height → `src "none"` → no filter at all), and reported
  "applied" anyway. On the commissioning geometry (720×1280 on
  1080×1920 fit) the net result was no reliable visible movement.
- **Canvas positioning**: new `display.canvas_geometry()` computes a
  display-proportional canvas in video pixels (canvas = display ÷ scale)
  and places content at its centered position + offsets — `crop{...}`
  clips whatever passes the canvas edge, `croppadd{...}` pads the rest
  black. The fullscreen surface never moves (Wayland window positioning
  is never involved); offsets are exact display px (+x right, +y down),
  scaling stays exact, uncovered area renders black. Supports partial
  and near-full offscreen offsets (clamped to ≥1 px visible).
- **Robust dims**: PNG sources get IHDR dims from the file itself — image
  offsets now work without probed metadata; unknown dims are reported
  honestly (`offsets_skipped` + warning) instead of silently dropped.
- **Diagnostics**: `last_geometry`/`backend_geometry` now carry
  `canvas`, `content_rect` (display px), `filter` (the exact
  video-filter spec applied), `offset_requested`, `offsets_skipped`.
- **Studio**: offset controls gain numeric inputs, ±1/±10/±50 nudges,
  a Center reset, direction hints; existing applied/pending/unsupported
  reporting unchanged. Test Display pattern unchanged (crosshair,
  boundary, safe-area, resolution readout).
- Live offset changes still restart playback at the current position
  (the filter attaches at media build); when idle they apply on the
  next play — same contract, now actually effective.
- Underlay/audio regressions preserved: window lifecycle untouched,
  underlay still silent and fullscreen.
- Tests: 9 canvas-math + 4 backend filter/diagnostic regressions;
  suite ~421. Physical validation procedure in docs/commissioning.md —
  pending hardware.

## [0.6.2] — 2026-12-05

### Fixed — audio mixer integration (Pi 5 commissioning)

- **Root cause**: the `character_media` → content-player volume link
  (`media_volume_cb → media.set_volume`) only ran inside
  `_push_volume(inst)` when a standalone audio-file *instance* existed
  on the media bus, and in `_finish`. Video playback creates no such
  instance, so `set_volume`/`set_mute` → `_reapply` iterated instances
  only — **mixer changes never reached the content player**, the one
  audible source on the mirror. The callback also computed
  `master × bus × duck / 1e4` → a 0–1 value into a 0–100 setter
  (effectively mute), and `_finish` restored master-only level.
- **Bus-level media link**: `_media_effective()` computes
  `master × character_media × duck` (0–100, ceiling-capped, mute/solo
  gated); `_push_media_volume()` pushes it to the content player,
  value-diffed, from `_reapply` (instant mixer response) and `pump()`
  (duck-ramp convergence). Media started later inherits the live mixer
  state; no arbitrary delays.
- **Bus solo**: `soloed` flag per bus, `set_solo()`, `POST /audio/solo`,
  Studio `audio_solo` + mixer S buttons; solo gates every other
  non-master bus including `character_media`.
- **Diagnostics**: `/audio/status` snapshot gains `solo_active` and
  `media_link` (`effective_pct` → `pushed_pct` → `player_pct` applied
  on the VLC player); mixer page shows the live link value. API errors
  already surface as Studio toasts.
- SimulatedRuntime wires the same media-volume link for parity.
- Underlay regression preserved: underlay instance is `--no-audio`
  (silent); no display window lifecycle touched.
- Tests: 13 new media-link/solo regressions; suite ~408.

## [0.6.1] — 2026-12-05

### Fixed — display stabilization (Pi 5 desktop flicker)

- **Root cause**: libvlc destroys its video window on every `stop()`,
  and `LibVlcBackend.play()` always stopped first — every transition
  (idle→video, video→idle, video→video, errors/interruption) passed
  through a window-less gap where the compositor exposed the desktop.
  A 0.2 s end-of-media timer widened the gap.
- **Persistent black underlay**: a second libvlc media_player on its own
  Instance loops the black frame fullscreen for the Runtime's entire
  lifetime. It maps once at engine start, before any content window, so
  every content vout maps/unmaps above it — gaps now show black, never
  the desktop, and the fullscreen layer stays occupied so the
  panel/taskbar can't resurface mid-transition. cvlc fallback gets a
  persistent underlay subprocess for parity.
- **End-of-media delay removed**: return-to-black now fires immediately
  off the libvlc event thread; terminal playback status (`completed`/
  `failed`) is preserved on the tracker so Studio still observes the
  outcome after the surface returns to black.
- **New display config key** `persistent_underlay` (default `true`,
  applies live via `POST /display/config`); underlay follows the
  `fullscreen` setting (skipped in windowed mode) and drops during
  maintenance so the desktop remains intentionally reachable.
- Tests: 9 underlay regressions against the real LibVlcBackend with a
  stub vlc module; suite 395. Physical 50-cycle validation procedure in
  docs/commissioning.md — pending hardware.

### Fixed — Runtime device routing & dependency declaration (Pi 5 commissioning)

- **`default_device()`** (`studio/services/adapter.py`) selected the
  alphabetically-first *live* device of any type — an ESP32 named
  earlier than the mirror could win runtime traffic (media transfers
  routed to a lighting controller). Now restricted to
  `device_type == "runtime"` (NULL/blank treated as runtime), live
  preferred, simulated fallback.
- **New `resolve_runtime_device()`**: explicit `device_id` selections
  are type-checked — choosing an ESP32 for a runtime operation returns
  `422 unsupported_device` with a named message instead of silently
  targeting it. Applied to media transfer/play, Control Center calls,
  and experience deploy/execute/publish/launch/monitor paths. The
  old "explicit id → silent fallback to default" behavior in
  `control.py` is gone.
- **Media Library**: explicit target-runtime picker (live vs
  simulated labeled); transfer/play responses and toasts now name
  the destination device; failure logs include the target name.
- **`requests==2.32.3` added to `runtime/requirements.txt`** — the
  Sprint 6 ESP32 health provider imports it; a fresh Pi 5 install of
  v0.6.0 crashed at startup (manually installing `requests` was the
  field workaround). New `tests/test_device_routing.py` walks every
  third-party import in `runtime/` and asserts it's declared —
  clean-environment coverage, not just a string check.
- Tests: 15 routing/dependency regression tests; suite 386.

### Changed — Experience Designer: visual authoring & cue choreography

- **Experience Designer rebuilt** (`experience_lab.html`) as a creative
  authoring surface — no JSON editing for normal work:
  - Scene navigator: ordered list with stage, cue count, entry badge,
    estimated duration, next-scene link, validation; add / rename /
    duplicate / reorder / delete-with-confirm. Reordering never rewrites
    explicit `next`/transition references.
  - Human-readable cue cards: name, action label, asset/effect/bus
    summary, start condition ("On scene entry", "After 2.0s", "After
    'x' completes"), completion ("waits for it to finish"), required,
    estimated duration; edit/duplicate/reorder/delete.
  - Cue editor modal: categorized action picker (human labels derived
    from `CUE_ACTION_META`, so unsupported actions can't appear),
    human trigger + completion pickers, action-specific structured
    fields, required flag, and an Advanced section (timeout, on_failure,
    shared, retry, condition JSON) that preserves untouched params.
  - Media cue editor: specific-asset vs category modes with character +
    pick-rule controls; visual asset browser (search, character,
    category, type, availability filters) with inline video/image
    preview via `/media/file/{id}` — Studio-side only, never activates
    hardware.
  - Lighting cues: preset, zone (from Lighting Lab zones), effect,
    color, brightness, transition; audio cues: asset/clip, bus labels,
    gain, fades, loop, dialogue, presets and sound groups.
  - Read-only choreography overview per scene: per-subsystem tracks
    (media/lighting/audio/voice/physical/control) showing sequential
    vs parallel layout, estimated durations and indeterminate marks —
    labeled as estimates.
  - Scene-level rehearsal: "Rehearse" jumps straight into the selected
    scene against simulated subsystems (existing rehearsal engine —
    still no hardware path).
  - Header groups draft actions (Save/Validate/Rehearse) vs live
    actions (Publish/Launch/Monitor/Rollback) with confirms on the
    live ones.
- **Shared contract** (`experience_contract.py`): `CUE_ACTION_META`,
  `TRIGGER_META`, `COMPLETION_META` human-facing metadata (picker
  contents are contract-derived — fakes impossible). New validation:
  circular `on_cue` dependencies (error), simultaneous display-surface
  requests (warning — the runtime already serializes them safely;
  kept advisory so existing definitions stay deployable), unordered
  display cues (warning), required media
  cue completing on ack (warning), scene timeout vs known required
  durations (warning, via new optional `resolve["duration"]`).
- **Tests**: 22 new in `tests/test_experience_designer.py` — meta
  coverage, all new validation rules, editor param preservation,
  specific/category asset persistence, sequential `on_cue` +
  adapter-completion playback, parallel dispatch, scene rehearsal,
  sim-only rehearsal, publish blocking, ONP + stable-id compat.
  Suite: 370.

## [0.6.0] — 2026-12-30

### Added — System Health & Diagnostics Engine (SHDE) + Studio Health Center

- **Shared contract** `shared/diagnostics_contract.py`
  (`DIAGNOSTIC_CONTRACT_VERSION = "1.0"`): health classes
  HEALTHY/DEGRADED/FAULTED/OFFLINE/MAINTENANCE/UNKNOWN, integration
  status, subsystem descriptor/health-record schema, metric validity
  (value/unit/stale/supported), fault codes + lifecycle
  (detected→confirmed→active→recovered→historical), event types,
  deep `redact()` for snapshot export.
- **Runtime SHDE** (`runtime/health/`): provider registry, threaded
  collection scheduler (interval/timeout/stale thresholds
  configurable), health assessment, fault lifecycle with dedup +
  `occurrences`/`first_seen`/`last_seen`, persistent SQLite journal +
  bounded metric history (`<media_dir>/health.db`), diagnostic
  snapshot generation with redaction. Runs without Studio; keeps
  last-known metrics marked stale when collection fails.
- **ESP32 diagnostic provider** (`runtime/health/providers/esp32.py`):
  live HTTP client (transport `http` + `esp32_devices` registry for
  multi-controller) and sim client; identity, connectivity
  (latency/RSSI/failure/recovery counters + loss timestamps),
  controller resources (uptime/heap/restart), extensible sensor
  records, lighting output state, firmware compatibility gate,
  controller-restart detection, graceful degradation when a firmware
  endpoint is unsupported.
- **Runtime host provider** (`runtime/health/providers/runtime_host.py`):
  reuses `runtime/diagnostics.py` host metrics.
- **Firmware** (additive, API-compatible): `mac`, `boot_count`,
  `last_cmd_ms` in identity/status; new `/api/v1/sensors` endpoint
  returning extensible per-sensor records (configured/commissioned/
  reading/unit/valid/last_transition); `sensors` echoed in config.
  Older firmware without the endpoint degrades gracefully
  (unsupported capability, not a fault).
- **Runtime API** (`/api/v1/health/*`): system overview, subsystem
  list/detail, events (filterable), faults, bounded metric history,
  snapshot — all behind the existing bearer auth.
- **Studio Health Center** (`studio/routes/health.py`, nav item
  "System Health"): overview cards per subsystem with honest
  placeholders for pending integrations, live ESP32 detail view
  (identity/connectivity/resources/sensors/lighting/events/metric
  trend), filterable diagnostic event console with pause/resume,
  snapshot JSON download, MERLIN informational placeholder,
  multi-device selector distinguishing live vs simulated.
- **Studio adapters**: `RuntimeClient.health_*` methods;
  `SimulatedRuntime` full SHDE surface via an in-process engine with
  `_SimHost` provider — health data is labeled simulated.
- **Fix**: `db_path` default resolution (`setdefault` couldn't
  replace an existing `None` key — health store silently disabled).
- **Docs**: commissioning Tests A–H, architecture §SHDE, api.md
  endpoint contracts, `docs/capabilities/v0.6-health.yaml`.
- **Tests**: 26 new in `tests/test_health.py` — contract validation,
  collect/disconnect/recovery/restart, fault dedup + lifecycle, stale
  marking, metrics history, persistence across restarts, snapshot
  redaction, multi-ESP32, old-firmware tolerance, runtime API auth +
  contracts, Studio API/pages. Suite: 347.

## [0.5.2] — 2026-12-28

### Fixed — Audio Lab stabilization & UI refinement

- **Root cause of stuck "connecting…" mixer**: `audio.html` declared
  both `id="mixer"` and `function mixer()` — the global function
  binding shadowed the element, so `mixer.innerHTML = …` wrote an
  expando onto the function object and the DOM never updated (success
  and error paths both dead-ended silently). Not the same defect class
  as the v0.5.1 ESP32 envelope bug — verified distinct root cause.
- **Device picker**: ESP32 effects controllers now render disabled
  with reason ("no audio engine"); live runtimes below
  `AUDIO_MIN_RUNTIME_VERSION` (0.5.0) are disabled as incompatible;
  unversioned live runtimes are selectable but badged
  "live · unverified". Default selection prefers an audio-capable
  live runtime. `/audio/api/*` returns 422 `audio_unsupported` for
  non-capable `device_id`s instead of proxying audio calls at a
  lighting controller.
- **Mixer redesign**: six static channel strips (Master, Character
  Voice, Character Media, Ambience, Sound Effects, Music) with
  vertical faders, configured volume, computed effective volume
  (master × bus × duck ÷ ceiling — labeled "eff", no fabricated
  meters), mute, per-bus duck badges and active-instance counts.
  Static DOM + value mutation means the 3 s poll can no longer
  interrupt an in-progress fader drag (`adjusting` set + focus guard);
  ducking fields likewise skip refresh while focused.
- **UI polish**: untyped `<input>`s now match the dark-theme selector
  (white preset fields fixed); human-readable bus labels everywhere
  (`AUDIO_BUS_LABELS`); ducking tooltips; backend/output/ceiling
  banner with `simulated`/`live` badges; "Import Audio Assets →"
  shortcut; actionable empty states for assets and presets; controls
  disable on unavailable/incompatible/disconnected states.
- **Monitor hardening**: Experience Monitor picker excludes
  `device_type != runtime`; its GET/POST APIs return 422
  `unsupported_device` for ESP32 targets.
- **Latent hazard removed**: `experience_lab.html` `function scenes()`
  collided with `id="scenes"` (same shadowing class as the mixer bug)
  — renamed `getScenes()` before it could bite.
- **Tests**: `tests/test_audio_lab.py` — 17 tests covering picker
  filtering/defaulting, legacy-runtime gating, status snapshot
  contract, mixer actions on the sim runtime, 422 rejection paths,
  preset round-trip, six-strip template contract, collision guard,
  poll guard, themed-input guard, monitor exclusion. Suite 304→321.
- Capability contract updated: `docs/capabilities/v0.5-audio.yaml`.

## [0.5.1] — 2026-12-28

### Fixed — ESP32 Device Manager connection test

- **Root cause**: `devices.html` `testFx()` read `r.data.compatible`,
  but the shared `api()`/`post()` helpers already unwrap the
  `{ok, data}` envelope — `r` IS the data. A *successful* connection
  threw `can't access property "compatible", r.data is undefined` and
  the catch masked it as "Connection failed". Latent since Sprint 3.1;
  not a Sprint 5 regression (the detail-page path was already correct).
- **`testFx` rewritten**: reads `r.compatible`, reports firmware/API
  version, simulated flag, and distinguishes compatible / incompatible
  / unexpected-response outcomes with defensive null handling.
- **`esp32_client` error taxonomy**: `Esp32Client._request` now maps
  `requests.Timeout` → `timeout`, `ConnectionError` → `unreachable`,
  non-JSON bodies → `bad_response`, and JSON payloads missing the
  ok/err envelope → `bad_response` (non-dict payloads no longer crash).
- **Route hardening**: `_call` maps `timeout`→504, `unreachable`→502,
  `bad_response`→502 (device error codes preserved in the envelope so
  device failures are distinguishable from Studio app errors).
- **`api_test` defensive identity parsing**: malformed identity
  payloads (missing `data`, missing `api_version`) report
  `compatible: false` + a `diagnostic` field + status `incompatible`
  instead of a 500. Response now includes `expected_api_version`.
- Defensive `.get("data")` extraction in config-apply and play-effect
  response handling (no more crashes on odd device payloads).
- **Tests**: `tests/test_esp32_connection.py` — 13 tests (success
  contract, unreachable, timeout, non-JSON/malformed/wrong-shape
  payloads, missing api_version, incompatible major, backward-compat
  minor, auth-failure code passthrough, capabilities proxy +
  device-error passthrough, frontend contract guard, 404).

## [0.5.0] — 2026-12-28

### Fixed — Sprint 4 defect
- **Validator reachability**: scenes reached only by `control.transition`
  /`control.branch`/`control.random` cues were flagged unreachable
  (seeded North Pole `manifestation`). The fixpoint now follows all
  scene-jumping cue targets; branch/random targets are validated too.

### Added — Audio Engine & Audio Lab

- **`runtime/audio_engine.py`**: pluggable `AudioEngine` over six
  logical buses (master, character_voice, character_media, ambience,
  sound_effects, music). `VlcAudioBackend` (one libVLC MediaPlayer per
  instance — same dependency as video, Pi 3/5 capable) and
  `SimAudioBackend` (deterministic, injectable clock, labeled
  simulated). Per-instance gain, looping, fades, per-bus concurrency
  limits with priority steal, seeded-RNG sound groups, `pump()`-driven
  ramps — no sleeps in handlers.
- **Ducking**: policy-driven (trigger buses + `dialogue` flag +
  ref-counted `duck_hold` for embedded video dialogue), attack/release
  ramps, overlapping triggers don't restore early. `character_media`
  bus level drives the video player's audio volume.
- **`AudioSubsystem`** (`runtime/subsystems.py`) replaces the audio
  stub: `audio.play|loop|play_group|stop|stop_all|pause|resume|fade|
  set_volume|set_mute|apply_preset` cues; per-bus `audio:<bus>` resource
  ownership; instance→cue completion; safe_state silences all.
  Deploy-time `experience.audio_groups` + `audio_ducking` wire
  per-experience acoustics.
- **Runtime API**: `/audio/status|play|stop|stop_all|volume|mute|
  ducking|test`; `/capabilities` now reports audio backend, buses and
  output devices.
- **Studio Audio Lab** (`/audio/`): live mixer (bus volumes, mutes,
  ducking config, instances, stop-all), Sound Designer (asset→bus
  assignment, gain, loop, dialogue, browser preview vs explicit live
  test), reusable `AudioPreset`s.
- **Media Library**: audio-specific asset fields (`audio_bus`,
  `default_gain`, `is_dialogue`, `sample_rate`, `channels`) synced to
  the runtime meta index.
- **Character acoustic profiles**: `characters.acoustic_profile` JSON +
  detail-page editor (voice/media gains, ceiling, ambience/awakening/
  departure/reaction groups, fades, ducking) — data-driven, no code.
- **SimulatedRuntime** now embeds the real engine on `SimAudioBackend`
  (true bus/ducking telemetry in sim mode); **RehearsalSession** runs
  the same engine on the fake clock — rehearsal shows real bus
  allocation/ducking/fades and can never reach hardware.
- **Experience Lab**: typed audio cue controls (asset picker, bus
  selector, gain/fade/dialogue fields, preset field); monitor shows
  live audio bus/instance/duck telemetry.
- **North Pole** acoustic choreography (seed_rev 2, drafts upgraded
  only): bells + ambience fade-in, magical chime, dialogue ducking on
  greeting/farewell clips, reaction group, recovery fades all
  experience audio.
- **MERLIN backlog** entry in `docs/roadmap.md` + machine-readable
  capability contract `docs/capabilities/v0.5-audio.yaml`.
- **Tests**: `tests/test_audio.py` — 39 tests (lifecycle, buses, volume
  math, ducking incl. overlap + holds, fades, groups, concurrency,
  failures, adapter, rehearsal isolation, runtime+Studio APIs,
  asset/character fields). Suite 252→291 green.

## [0.4.0] — 2026-12-28

### Added — Experience Director & Experience Lab

- **`runtime/experience_director.py`**: master orchestrator executing
  versioned **Experience → Scene → Cue** definitions. Scene→cue pumping via
  `tick()` (monotonic, injectable clock); lifecycle stages dormant →
  detection → anticipation → manifestation → engagement → departure →
  recovery → completed/aborted/faulted; presence state machine
  (absent/candidate/present/departing) with `confirm_ms`, debounce,
  `departure_delay_ms`; auto-activation, cooldown, `max_duration_s`,
  scene timeouts with configured behavior; resource conflict
  serialization; per-cue required/optional failure policy; manual-override
  and maintenance priority; bounded command timeouts with correlation IDs
  and stale-ack rejection.
- **`runtime/subsystems.py`**: runtime-bound subsystem adapters — media →
  `MediaEngine`, lighting → ESP32 coprocessor `send()` aligned to
  `ESP32_COMMANDS`; audio/voice/physical ship as explicitly-marked
  simulation stubs (no hardware claims).
- **`shared/experience_contract.py`**: lifecycle/cue/trigger/event
  constants, resource map, declarative definition validator (unreachable
  scenes, bad references, dependency cycles, resource conflicts).
- **Runtime API** (`runtime/api.py`): `POST /experiences/definition`
  deploys a published definition, `GET /experiences/director` snapshot,
  `POST /experiences/start|abort|depart|estop|event`,
  `GET /experiences/log`; persisted definitions re-deploy at boot so
  Studio disconnection never stops an experience. Legacy step-list
  engine untouched.
- **Studio Experience Lab**: `experience_lab.html` directed editor (scene
  navigator, structured cue forms with asset/effect selectors,
  transitions, read-only choreography preview, validation panel),
  `experience_monitor.html` live Execution Monitor (director state, cue
  tracks, resource ownership, event tail, start/depart/abort/E-STOP),
  library columns distinguishing `sequence` vs `directed` kinds.
- **Rehearsal Mode** (`studio/services/rehearsal.py`): deterministic
  fake-clock sessions running the real Director against simulated
  subsystems only — inject events, tick time, pause/resume, per-subsystem
  availability toggles; can never touch live hardware.
- **Publication pipeline**: draft→publish validates + versions the
  definition, syncs to runtime via existing deploy path, rollback to prior
  published version; active executions stay pinned to their start version.
- **`Experience` model**: `kind`, `status`, `version`,
  `published_definition`, `intensity`, `sync_state`, `enabled`, `tags`
  columns via idempotent additive migration.
- **Seeded reference**: "Operation North Pole" (Santa) — 7 scenes
  (dormant→anticipation→manifestation→engagement→greeting→farewell→
  recovery) demonstrating presence-activation, timed/event-driven cues
  and graceful departure; runs generically through the Director.
- **Tests**: `tests/test_director.py` (24, fake-clock unit coverage) +
  `tests/test_experience_lab.py` (12, incl. North Pole end-to-end
  rehearsal). Full suite 252→252 green.

## [0.3.2] — 2026-12-27

### Fixed — ESP32 firmware compilation (Sprint 3.1.1)

- **Config split**: `config_secrets.h` now carries credentials only
  (`WIFI_SSID`/`WIFI_PASS`/`API_TOKEN`); non-sensitive hardware defaults
  moved to committed `src/config_defaults.h`. Missing file or macro →
  explicit `#error` naming the fix; empty token denies auth rather than
  silently opening.
- **FastLED lifecycle**: `releaseLeds()` is not a FastLED 3.10 API —
  controllers are now registered once at `setup()` on fixed pins
  (18/19/23/27), each owning a 128-px region of the shared buffer.
  `apply_config` validates only; restored NVS configs bind strips at boot.
- **`LED_BUILTIN`**: replaced with opt-in `DIAG_LED_PIN`; `/capabilities`
  reports `diag_led` honestly, `gpio` test pattern → explicit
  `unsupported` when absent.
- **ArduinoJson**: `String("out") + n` inside `|` defaults materialized
  to `String` first (StringSumHelper conversion error).
- Pinned `FastLED@3.10.10`, `ArduinoJson@7.4.3` to the verified bench set.
- Added `.github/workflows/firmware.yml` — CI compiles esp32dev with the
  example secrets on every firmware change.

### Verified

- `pio run -e esp32dev` **SUCCESS** locally (RAM 15.1%, Flash 67.2%).

## [0.3.1] — 2026-12-26

### Added — Sprint 3.1

- Device Manager: multi-type cards, FX registration workflow,
  commissioning badges, `/devices/<id>/fx` detail page with checklist.
- Lighting Lab live-hardware mode (sim|live|both), capability-aware
  effect enablement, Studio-side lease management.
- Firmware: NVS config persistence, honest capability advertising,
  explicit `unsupported` for stub test patterns.

## [0.3.0] — 2026-12-25

### Added — Sprint 3

- Multi-type device registry (`runtime`|`esp32`), ESP32 contract client
  + `SimulatedEsp32`, `/esp32/api` routes, firmware skeleton
  (`firmware/effects_controller`), commissioning guide.

### Fixed

- **MM-011 — media_type silently dropped**: `MediaEngine.play()` only
  honored an explicit `media_type` argument; the animation engine never
  passed it, sequences only mapped video/audio actions, and
  `/playback/play` ignored the asset's stored meta. Image clips therefore
  never received `image-duration=-1` and expired after VLC's ~10 s image
  demux default. `media_type` is now inferred from asset meta → file
  extension at the engine level, covering every call site.
- Added `experiments/mpv-poc/` — standalone MPV persistent-display
  proof-of-concept (MM-012 evaluation harness; isolated, no runtime
  changes).

## [0.2.1] — 2026-12-22

Hardware commissioning + stabilization release. Corrects defects found
running v0.2.0 on the physical Pi 3 (Raspberry Pi OS Trixie, Wayland +
XWayland, VLC 3.0.24, rotated 600×1024 portrait display). No new features.

### Fixed

- **Black display failure (MM-001/002)**: the embedded black-frame PNG was
  a truncated 70-byte file (no IEND, bad IDAT) → `libpng error: IDAT:
  incorrect data check` → surface failed → desktop exposed on Return to
  Black. Replaced with a pure-Python PNG encoder (no image-library dep),
  a real decode validator (`validate_png`), and startup regeneration of
  invalid cached `.black.png` assets. `black()` now returns a result dict
  (`{"black": bool, "surface": str}`); non-loop playback auto-returns to
  black on end/error so a finished clip never freezes a frame.
- **Display geometry detection (MM-003/004)**: SSH-launched runtimes
  detected "x11" from `DISPLAY=:0` and skipped wlr-randr entirely; the
  xrandr parser then matched the *native* `1024x600` mode line instead of
  the *effective* `600x1024+0+0 right` geometry → fit calculated against
  the wrong viewport (rendered ~338×600). `probe_display` now discovers
  the Wayland socket under `/run/user/*/wayland-*` regardless of env,
  prefers wlr-randr (transform-aware: 90/270 swap native dims, scale
  divides), and parses xrandr effective geometry + `current W x H` rather
  than native modes. Reports 600×1024 portrait, transform, rotation.
- **Calibration controls inert (MM-006/007)**: `set_display_config`
  rebound `display_cfg`/`display_size` dicts while the backend held
  references to the originals → every control was a silent no-op.
  Both dicts are now mutated in place; the response returns an `applied`
  block distinguishing `applied_now` / `pending` / `unsupported`, and
  the backend records `last_geometry` (visible via `/display/status`).
  Non-black `background_color` is honestly reported unsupported (libvlc
  letterbox is always black). Offsets now realized via croppadd padding
  (pads are doubled — VLC centers the padded frame); changing offsets
  during playback restarts the clip at the current position.
- **Test Display was a stub (MM-008)**: now renders a real calibration
  pattern on the surface — boundary, centerlines+crosshair, corner
  brackets, 5% safe-area outline, up arrow, resolution readout — sized to
  the effective display; auto-restores black after N seconds (explicit
  exit: any play/black/maintenance command); refused during maintenance.
- **Screenshot skipped grim under SSH (MM-009)**: capture used the same
  env-only session check that marked the session "x11". It now shares
  `diagnostics.session_env()` socket discovery, so grim is found and used
  on Wayland even when launched via SSH; failures return an actionable
  message. Simulator screenshot replaced the same corrupt PNG.
- **Maintenance didn't release the surface (MM-010)**: `release()` only
  stopped media — the libvlc vout window persisted. It now exits
  fullscreen and destroys the media_player (recreated lazily on next
  play); enter/resume return `surface_released`/`black` so Studio can
  confirm execution, not just acceptance.

### Added

- `POST /display/refresh` — re-probe compositor/display geometry at
  runtime without restart (MM-005); `/display/config` POST returns an
  `applied` block; `/display/status` adds `backend`, `backend_geometry`,
  `transform`.
- Studio: "Refresh Detection" button on the display page; Apply feedback
  distinguishes applied-now / pending-restart / unsupported; maintenance
  feedback surfaces partial failures.

### Changed

- `runtime/display.py` gained a pure-Python PNG encoder + decoder-based
  validator + calibration-pattern generator (still zero image-library
  dependencies).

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

## v0.3.0 — Sprint 3: ESP32 Physical Effects Controller (foundation)

- Multi-type Device registry (runtime | esp32): platform/firmware/API
  version, commissioning status, config revision, outputs, zone map,
  notes — additive migration; existing devices default to `runtime`.
- `studio/services/esp32_client.py`: REST contract client v1.0 (identity,
  capabilities, status, diagnostics, config, state, effects, alloff,
  test, restart) + `SimulatedEsp32` implementing the same contract;
  shared between Studio and the future Pi integration.
- `/esp32/api/...`: register, test-connection (commissions on API-major
  match), proxies, validated atomic config apply (GPIO + zone-map
  validation; config_state local|pending|synced|failed), zone-map
  endpoint with overlap/shared rules, live play/stop/alloff, hardware
  test patterns, restart.
- Firmware skeleton `firmware/effects_controller/` (PlatformIO,
  Arduino-ESP32, FastLED): contract endpoints, local effect engine
  (off/solid/fade/breathing/chase/comet/twinkle), command-lease
  fail-safe, blackout-latched safe startup, config validation, watchdog
  yield. See README for documented deviations (compile-time FastLED
  pins, GRB baseline).
- `docs/esp32-commissioning.md`: Stage A/B guide + troubleshooting.
