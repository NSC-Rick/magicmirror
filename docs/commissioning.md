# Commissioning Checklists

## v0.6.0 — System Health & Diagnostics Engine

Physical bench-test procedure per sprint spec §13. **None of these are
claimed verified on hardware** — they are owner procedures for the
first live ESP32 bring-up. Simulated paths are covered by
`tests/test_health.py`. Requires firmware with the additive
`mac`/`boot_count`/`last_cmd_ms` fields and `/api/v1/sensors`
(older firmware still works — sensor detail reports
"unsupported by firmware" instead of faulting).

Prerequisites: Runtime config `health.enabled: true` (default),
`esp32.transport: http`, `esp32_devices: [{id, base_url}]` pointing at
the real controller. Studio shows the device in the Health Center
picker.

### Test A — Live connectivity
Power the ESP32 on the bench network. Health Center → select the live
device (badged "live", not "simulated") → ESP32 detail view shows
firmware version, API version, MAC, Wi-Fi RSSI, request latency,
uptime and free heap — real values, all within the stale threshold.
Overall health HEALTHY; `device_connected` event in the console.

### Test B — Device disconnection
Cut ESP32 power or network. Within `health.interval_s` +
`health.stale_after_s` (defaults: detect within ~10 s, stale at 45 s):
health flips HEALTHY → DEGRADED → OFFLINE after
`confirm_collections` failures; `device_disconnected` event +
`device_unreachable` fault appear in the journal; last-known metrics
remain visible, each flagged **stale**.

### Test C — Automatic recovery
Restore ESP32 power. Without restarting Runtime or Studio: collection
resumes, health returns HEALTHY, `device_recovered` event logged, the
`device_unreachable` fault shows lifecycle `recovered` with
`recovered_at`, and the incident remains in the historical journal
(reboot Runtime — it persists in `health.db`).

### Test D — Controller restart
Reset the ESP32 while connected. A `controller_restart` event is
emitted when uptime regresses; uptime and `boot_count` update on the
detail view; connectivity counters show a new recovery.

### Test E — Standalone operation
Close Studio entirely (Runtime keeps running). Disconnect and
reconnect the ESP32. Reopen Studio → the disconnect/recovery events
and the fault lifecycle appear in the console — Runtime captured the
incident independently; nothing is lost with Studio closed.

### Test F — Diagnostic snapshot
Health Center → **Download Snapshot**. Verify the JSON contains
timestamp, runtime version, device inventory, all subsystem records,
active faults, recent events and capabilities — and that no API
tokens, Wi-Fi credentials or secret-like config values appear
(redaction is also covered by `test_snapshot_and_redaction` and the
runtime-API snapshot test).

### Test G — Performance
Run an existing experience (video + audio + lighting cues) with
collection active. No observable playback stutter, audio glitches or
lighting command delay — collection runs on its own thread at
`interval_s` cadence and never blocks the experience path.

### Test H — Sensor & lighting commissioning
With sensors physically wired and zones configured: PIR/ToF records
on the detail view show `configured`/`commissioned`, live reading +
unit + validity + last transition; lighting section shows GPIO/zone/
LED-type assignments, last command + acknowledgment timestamps and
any controller warnings. Unwired sensors read as unconfigured —
never as healthy.

### Not executable until hardware arrives
Tests A–H all require the physical ESP32 on the bench network; only
the simulated equivalents have been exercised automatically. Report
results per test when run — do not mark unexecuted items passed.

> **Baselines:** see `docs/acceptance-record.md` — PoC tags are
> prototype references, not accepted production releases; it records
> what was physically accepted, under which parameters, and how to
> restore each baseline.

## v0.5.0 — Audio Engine & Audio Lab

All items are **owner bench procedures — none claimed verified on
hardware**. Simulated paths are covered by `tests/test_audio.py`.

### 1. Audio device detection
- Studio → Audio Lab → "outputs:" line lists backend-reported devices.
- Pi 5 has **no onboard analog jack** — use HDMI audio or a USB DAC.
- Pi 3 analog jack works via ALSA `default`/`bcm2835 Headphones`.

### 2. Output device selection (unified mixer)
- Set `audio.output_device` in `runtime/config.yaml` to the stable
  card-name spec (`plughw:CARD=Device,DEV=0`; `null`/absent = system
  default). Restart runtime; `/audio/status` shows `backend: mixer`.
- **Single-owner architecture (commissioned PoC A/B2):** ONE `aplay`
  child owns the resolved card for the process lifetime; every audio
  source — cues, ambience, video dialogue — is ffmpeg/wave-decoded and
  mixed in-process at 48 kHz s16 stereo. `pcm_holders` must equal
  `{aplay}` (see `/api/v1/health/audio` detail).
- **`output_share`/`output_rate` are RETIRED** — they described the
  dmix promotion that physical testing proved SILENT on this
  hardware (every multi-client route fails). They are accepted-but-
  ignored with a deprecation warning; remove them from configs.
- A missing or unresolved device is explicit degraded readiness —
  the runtime NEVER silently substitutes simulated audio on
  commissioned hardware (`audio_output` readiness record carries the
  fallback reason).

### 2a. Mixer hardware validation (before runtime deploy)
```bash
sudo systemctl stop magicmirror-runtime
# PoC A regression — the commissioned mixer harness itself:
sudo -u rick env MM_AUDIO_DEVICE='plughw:CARD=Device,DEV=0' \
  python3 scripts/poc/mixer_poc.py --selftest      # logic only
sudo -u rick env MM_AUDIO_DEVICE='plughw:CARD=Device,DEV=0' \
  bash scripts/poc/poc_60_unified_mix.sh           # physical mix
# expect: output opens == 1; 0 source/sink underruns; 0 limiter;
# pcm_holders == {aplay}; dialogue+SFX audibly coexist.
sudo systemctl start magicmirror-runtime
```

### 2b. Lip-sync calibration (`av_sync_ms`)
Video leads embedded audio by a per-hardware pipeline latency —
physically measured on the commissioned Pi at **250 ms** (PoC B2/C).
The runtime holds video this long at clip start (and pre-arms queued
transitions `transition_lead_ms` ahead) so predecoded audio catches
the presentation point.

- Calibrate on the target device in ~25 ms steps:
  `POST /api/v1/audio/av_sync {"ms": 250}` — takes effect immediately
  and persists to `.audio.json` (survives restarts).
- `media.transition_lead_ms` defaults to `av_sync_ms`; override only
  if queued-transition seams need a different lead than clip starts.
- The install template seeds `av_sync_ms: 250` — per-hardware, not
  universal. A different speaker path (e.g. HDMI audio) recalibrates.

### 3. Individual bus playback
- Audio Lab → Sound Designer → pick asset + bus → **Test on Runtime**
  → audible only on that bus's output; mixer shows the instance.

### 4. Concurrent video + audio
- Play a video clip, then test an `ambience` bus asset — both audible;
  no video interruption.

### 5. Embedded video audio volume
- Mixer `character_media` slider adjusts embedded video audio live.

### 6. Dialogue ducking
- Loop ambience; trigger a `dialogue`-flagged play (or media cue with
  `dialogue: true`) → ambience ducks ~`amount_pct`, restores after
  `release_ms`. Verify no premature restore across overlapping lines.

### 7. Fades and transitions
- `fade_in_ms` on a play cue ramps up; `audio.fade`/`stop` with
  `fade_out_ms` ramps down then stops (monitor instance states).

### 8. Experience Director audio sync
- Rehearse North Pole: cues land on expected buses; `audio_started`/
  `audio_completed` events appear in the rehearsal log; instance
  telemetry shows bus, loop, gain.

### 9. Output failure / recovery (controlled fault injection)
- Kill the `aplay` child mid-experience (`pkill -f 'aplay.*-t raw'`)
  → the mixer supervisor reopens the output inside the cooldown
  (`output_reopens` increments in `/api/v1/health/audio`); cues keep
  their logical position, video continues.
- USB speaker unplug/replug (bounded, one cycle — not a stress test):
  `audio_output` readiness goes degraded with `audio_output_missing`;
  replug re-resolves the stable id and the next reopen recovers —
  no restart.
- Kill one ffmpeg decoder (`pkill -f 'ffmpeg.*-f wav'` on a specific
  source) → that source fails, its cue completes as failed, other
  buses and video are unaffected — no hang.

### 10. Emergency stop
- Monitor → E-STOP → all buses silence immediately, `audio_stopped`
  logged; nothing orphaned after abort either.

### 11. Runtime restart / safe startup
- `systemctl restart magicmirror-runtime` → no spontaneous audio;
  `audio.status` returns sane defaults (master 60, ceiling 90).

### 12. Complete North Pole acoustic walkthrough
- Full run: bells+ambience fade in (anticipation) → magical chime
  (manifestation) → greeting dialogue ducks ambience → engagement
  ambience loop + reaction group → farewell bells + dialogue →
  recovery fades all audio → dormant silence + cooldown.

## v0.4.0 — Experience Director & Experience Lab

All items below are **owner bench procedures — none are claimed verified
on hardware**. Simulated paths are covered by automated tests
(`tests/test_director.py`, `tests/test_experience_lab.py`).

### 1. Windows Studio — simulation mode

1. `deployment/windows/run.bat` → Studio opens.
2. **Experiences** → confirm library shows "Operation North Pole"
   (`directed`, draft or published) plus any legacy `sequence` rows.
3. Open it → directed editor renders scenes, cues, preview, validation.
4. **Rehearsal** panel → Start Rehearsal → `+10s` ticks and event
   injection (`presence_confirmed`) drive scene transitions; the log
   scrolls `cue_started`/`scene_entered`. No hardware touched
   (simulated adapters only — the badge stays visible).

### 2. Studio ↔ Pi runtime (ESP32 offline OK)

1. Boot the Pi runtime (`magicmirror-runtime.service`).
2. Studio → Device Manager → the Pi shows `live`.
3. Experience Lab → Publish → `sync_state` becomes `synced`.
4. **Execution Monitor** → device = Pi → director snapshot renders
   (presence `absent`, no active exec).

### 3. Runtime executing with ESP32 unavailable

- Launch North Pole → media/lighting/audio cues dispatch; lighting
  subsystem reports unavailable → optional lighting cues fail soft and
  the experience continues (per failure policy).

### 4. Runtime executing with ESP32 connected

- Lighting cues land on `glass_leds`/`halo` zones via
  `/esp32/command`; acks appear in `/experiences/log`.

### 5. Coordinated media + lighting

- Manifestation scene: arrival clip plays while warm festive lighting
  activates — Monitor shows both cue tracks active.

### 6. Sensor-driven activation

- With `activation.auto` + presence confirmed → the Director
  auto-starts North Pole (no Studio involvement). Studio disconnect
  mid-experience must not stop it (definition is persisted on the Pi).

### 7. Graceful departure

- Monitor → Depart → engagement exits via farewell → recovery →
  black display, lighting safe, cooldown active.

### 8. Manual override & emergency stop

- Lighting Lab manual control during an experience → Director
  suppresses automated lighting until release.
- Monitor → E-STOP → orchestration cancels immediately; display black,
  lighting off/safe, audio stopped; `emergency_stop` in the log.

### 9. Full Operation North Pole walkthrough

- Dormant → presence → anticipation (twinkle + bells) → manifestation
  (arrival clip + warm lights) → greeting → engagement (idle loop)
  → departure → recovery → `experience_completed`, cooldown set.
- Reproduce any run from `/experiences/log?exec_id=…`.

## v0.6.11 — Display config persistence + canvas pre-bake

Baked canvas is now the default positioning mode for NEW configs;
existing stored selections (`filter` or `bake`) survive restarts,
upgrades and partial Studio saves. Studio's saved config mirrors the
runtime's reported `configured` after a successful push, and the
Display page shows the live runtime config when reachable.

**Pre-bake deployed assets** (removes first-play transcode glitches):
after deploying assets to the Pi and confirming display geometry,
run `POST /api/v1/display/prebake` (optionally `{"assets": [ids]}`) —
each asset's baked canvas renders once in the background; check
`display_status()["prebake"]` for progress. Subsequent plays hit the
cache and start instantly — worth doing before an experience run when
positioning_mode=bake.

**Physical validation (owner: Rick)**:

1. `git pull`, restart `magicmirror-runtime`.
2. Confirm Studio → Display shows the runtime's actual
   `positioning_mode` (bake if that's what's running) — not a stale
   saved value.
3. Toggle Transitions on/off and Apply — offsets, scaling and
   positioning mode must be unchanged after the save.
4. `POST /display/prebake` after an asset deploy, then run ONP:
   first-play transitions should be as clean as warmed runs.

## v0.6.10 — Playback executor architecture (Pi 5)

v0.6.9 removed libvlc from status paths but the event *dispatcher*
still ran `old.stop()` inline (the swap commit) — it wedged on the
paused held player, and request threads backed up behind the next
`set_media`. v0.6.10 puts a single **`media-vlc-executor` thread** in
exclusive ownership of every content-player libVLC call; request,
director, dispatcher and timer threads only *submit* closures, so a
wedged native call can never block them. A `media-vlc-watchdog` thread
reports any command in-flight >8 s as a `media_executor_stall` event;
`playback_status` exposes `executor.{queue_depth, in_flight, stalled}`.
Stops unpause first (paused-input `stop()` is the libvlc hang).
`black()` is idempotent — with the underlay it's a content `stop`, no
black-png player churn.

**Default playback = legacy (v0.6.7) single-player semantics** —
`display.seamless_transitions` now defaults to `false`. Seamless is
not validated until it passes the acceptance runs below.

**Physical validation (owner: Rick)**:

1. `git pull`, restart `magicmirror-runtime`.
2. **Legacy gate — 20 consecutive ONP runs** (transitions OFF, the
   default): awakening→greeting auto-advance, both
   `playback_completed` events, monitor responsive every poll, no
   frozen frames, Recovery returns to black. Capture
   `kill -USR1 <pid>` stacks + `journalctl -u magicmirror-runtime -n 300`
   on ANY stall before restarting.
3. **Seamless gate — 50 consecutive runs**: Studio → Display →
   Transitions → **Seamless dual-player** → Apply, then run ONP
   repeatedly. No black flashes, no clipped dialogue (report any
   truncated line — that would mean the early hold fires too soon),
   monitor responsive, honest `media_executor_stall` events instead of
   silent wedges if the native path stalls.
4. Abort / E-STOP mid-clip during a stall attempt must still respond —
   the control path never touches libvlc directly now.
5. Verify `GET /playback/status` shows `executor.stalled: false` in
   normal operation.

**Deferred (documented, not shipped)**: a wedged native call cannot be
cancelled from Python — the executor stays blocked and reports it.
The real cure is process isolation (playback in a supervised
subprocess the runtime can kill + respawn); deferred until the
executor architecture proves out physically.

## v0.9.0-rc.9 — Supervised fatal recovery demonstration

Speculative warm-up is **off** (`media.player_warmup: false`, rc.9 —
the proven wedge trigger). Fatal stalls now arm an unconditional
`os._exit(70)` at declaration — `media.executor_term_grace_s` (10s)
is the bookkeeping window, not a gate.

**Controlled fault-injection on the Pi** — temporarily lower the
fatal bound so a wedge is quick to observe, then induce a real one:
inject a play on the *warm-up-disabled* system is harder; simplest
realistic demo is repeated USB-speaker disconnect mid-play to wedge
a native call, or a synthetic stall via a long-running native op.
Verify the recovery arc:

```bash
# 1. watch the unit during an induced stall:
sudo journalctl -u magicmirror-runtime -f &
systemctl show magicmirror-runtime -p MainPID -p NRestarts
# expect on FATAL: 'vlc executor FATAL' → bookkeeping logs →
#   'os._exit(70)' or 'fatal grace expired' → systemd restarts →
#   NEW MainPID and NRestarts++ within ~15s of the stall
# 2. black guard keeps the surface dark through the gap:
cat /tmp/mm-black-guard.json     # state transitions, runtime_alive
# 3. repeated stalls (3/hr) → readiness 'media_recovery' degraded
#    hold instead of a crash-loop — cat .media-recovery.json
```

## v0.6.9 — Playback concurrency hardening (Pi 5)

v0.6.8's seamless swap worked visually but physical polling wedged the
runtime: `playback_status()` called `libvlc_media_player_get_time()` on
every HTTP request, and a native lock held by a held/transitioning
input blocked every caller — 49 threads accumulated. v0.6.9 removes
ALL libvlc calls from status/diagnostic paths (positions come from the
event-fed tracker cache) and routes `audio_set_volume`/
`set_fullscreen` through the dispatcher thread.

**Physical validation (owner: Rick)**:

1. `git pull`, restart `magicmirror-runtime`.
2. Run ONP — transitions should still be seamless AND the Execution
   Monitor must stay responsive throughout (poll it continuously
   during the run: `watch -n1 'curl -s -o /dev/null -w "%{http_code} %{time_total}\n" .../experiences/director'`).
3. If seamless is implicated again on hardware, flip it off live:
   Studio → Display → **Transitions → Legacy stop→play** → Apply (or
   `display.seamless_transitions: false` in config) — restores the
   v0.6.7-validated path without redeploy; flip back anytime.
4. Capture `kill -USR1 <pid>` stacks if any endpoint stalls — send
   stacks + `journalctl -u magicmirror-runtime -n 300`.

## v0.6.8 — Seamless media transitions (Pi 5)

v0.6.7 sequencing worked but every clip boundary flashed black: the
content vout was destroyed and recreated per clip (`stop` →
`set_media` → `play`), and the auto-black frame played between them —
the underlay correctly hid the desktop, but black is what it shows.
v0.6.8 keeps TWO media_players: the outgoing player holds its final
frame (paused just before EOF) until the incoming player's first frame
maps on top, then it's released. No window-less gap ⇒ no black flash.

**Instrumentation in journald**: `holding final frame Nms before end`,
`seamless swap: outgoing player released`, and the failsafe
`incoming vout never mapped` — `journalctl -u magicmirror-runtime -f`
shows the exact transition timing per clip.

**Physical validation (owner: Rick)**:

1. `git pull`, restart `magicmirror-runtime`.
2. Run ONP: awakening → greeting → engagement — each boundary must cut
   straight to the next clip's first frame, no black dip.
3. Recovery scene still returns the surface to black; a lone clip
   followed by nothing returns to black after ~1.5 s hold.
4. Manual override mid-clip: new content cuts instantly over the old
   (no black gap); abort/estop unchanged.
5. Mixer still controls clip audio during and across transitions.
6. Repeat the two-clip run ≥20× — consistent, no freeze, monitor stays
   responsive; if anything looks wrong capture
   `kill -USR1 $(pidof ...)` stacks + journalctl before restarting.
7. Positioning: calibrated offsets/bake still apply — check
   `backend_geometry` if a clip lands wrong.

## v0.6.7 — Experience Director deadlock fix (Pi 5)

v0.6.6 fixed the self-abort but physical testing froze mid-experience:
Santa's awakening frame stuck, no `playback_completed`, Execution
Monitor HTTP timeout, process alive at low CPU. Root cause: a circular
lock wait — the director loop held `director._lock` inside
`player.stop()` (which waits for libvlc's input thread), while that
same input thread was delivering an event callback that blocked on the
director's lock. v0.6.7 decouples libvlc callbacks onto a queued
dispatcher thread and makes `snapshot()` non-blocking.

### Thread-stack capture — run BEFORE restarting the frozen runtime

The frozen instance (PID 141603) can still yield definitive stacks:

```bash
# Zero-install option A — py-spy (install once):
pip install py-spy          # or: pipx install py-spy
py-spy dump --pid 141603 | tee /tmp/mm_stacks.txt

# Option B — if py-spy unavailable: gdb python backtrace
sudo gdb -p 141603 -batch -ex 'thread apply all py-bt' 2>/dev/null \
    | tee /tmp/mm_stacks.txt
```

Expected signatures confirming the deadlock: a director thread inside
`media.play` → `stop` → libvlc call, a libvlc thread inside `_evt` →
`handle_event`, and an HTTP thread inside `snapshot`. After capture,
restart is safe. **Going forward** (v0.6.7+): `kill -USR1 <pid>` dumps
all thread stacks to journald — no tools needed:
`journalctl -u magicmirror-runtime -n 200`.

### Physical validation (owner: Rick)

1. `git pull` on the Pi, restart `magicmirror-runtime`.
2. Run ONP end-to-end: awakening plays to completion → greeting starts
   automatically → `experience_completed`. Event log shows
   `playback_started` + `playback_completed` for BOTH clips.
3. During playback, poll `GET /api/v1/experiences/director` in a loop —
   it must respond every time (may briefly return `state: "busy"`).
4. Manual override still works: trigger a category from Control Center
   mid-experience → `experience_aborted`.
5. Repeat the two-clip experience ≥20 consecutive runs — all complete.
6. No desktop flicker; underlay intact; mixer still controls audio.

### Secondary cue failures (config, not deadlock)

`perimeter` lighting zone is not in `ESP32_ZONES`, and audio assets
`magical_chime`/`christmas_soundscape` aren't on the device — cue
failures follow their `on_failure` policy. Fix in the experience
definition / media library, not runtime.

## v0.6.4 — Positioning validation fix (Pi 5)

v0.6.3's VLC-filter canvas produced no visible movement on the
physical mirror. v0.6.4 removes both candidate failure surfaces:
runtime-side ffprobe for missing asset dims, and a `positioning_mode`
setting — `"bake"` renders each clip onto a display-resolution canvas
via ffmpeg (deterministic pixels, no VLC filters involved), `"filter"`
keeps the v0.6.3 approach.

**Physical validation — perform on the Pi 5 (owner: Rick)**:

1. Deploy v0.6.4 (`git pull`, restart `magicmirror-runtime`).
2. **Run the standalone diagnostic first** (no Studio needed):
   `bash scripts/display_diagnostics.sh` — watch each timed test and
   answer its y/n prompts; it tells you which mechanism works and
   writes `/tmp/mm_display_diag.log` (send it back if anything fails).
3. If test B/C fail but D passes → in Studio → Devices → Pi → Display,
   set **Positioning = Baked canvas (ffmpeg)** → Apply.
4. Re-run the v0.6.3 checks: `offset_y +100` during playback → content
   down ~100 px; `-100` up; offsets+scale combined; Center resets;
   restart persists geometry; image asset positions identically.
   NOTE: first play of each asset+geometry transcodes for a few seconds
   (status shows `starting`); subsequent plays are instant (cached in
   `media/.canvas/`).
5. Diagnostics: `backend_geometry` now reports `positioning` (bake or
   filter), `dim_source` (meta/ffprobe/ihdr), and `offsets_skipped`
   with real reasons — "applied" is never claimed for skipped geometry.
6. Regression sweep: no desktop frames at any transition; mixer still
   controls baked clips (audio track is preserved into the canvas file).

## v0.6.3 — Display geometry & content positioning (Pi 5 re-verification)

**Defect**: Studio offset controls reported applied but produced no
visible movement. Root cause: a doubled single-side `croppadd` pad
relying on VLC re-centering — wrong scale semantics, no crop for
out-of-canvas content, and silently skipped when video dimensions were
unknown, while still reporting "applied".

**Fix**: `canvas_geometry` — content is positioned inside a
display-proportional canvas (video px) that maps 1:1 onto the
fullscreen surface: `crop{}` clips out-of-canvas edges, `croppadd{}`
pads the rest black. Exact offsets (+x right, +y down), exact scale,
stationary surface. New diagnostics: `canvas`, `content_rect`,
`filter`, `offset_requested`, `offsets_skipped` in `backend_geometry`.

**Physical validation — perform on the Pi 5 (owner: Rick)**:

1. Deploy v0.6.3 (`git pull`, restart `magicmirror-runtime`). Studio →
   Devices → Pi → Display.
2. Play a character clip (720×1280) from Media Library / Control Center.
3. During playback, Apply `offset_y +100` → content visibly moves DOWN
   ~100 px (playback restarts at position — expected). `offset_y −100`
   moves it UP. `offset_x` shifts left/right symmetrically.
4. Combine `scale_percent 90` with offsets → smaller content, still
   correctly offset; uncovered area is pure black — no desktop, no
   panel, no underlay flicker.
5. Center → offsets zeroed → Apply → content recentered.
6. Restart the Runtime, replay → geometry persists (`.display.json`).
7. Image asset with offsets → same positioning (IHDR dims).
8. Test Display still shows the calibration pattern and restores black.
9. Diagnostics: Studio display status / `GET /api/v1/display/status` →
   `backend_geometry` shows `canvas`, `content_rect`, `filter`,
   `offsets_skipped` (null when applied). If a clip still doesn't move:
   check `offsets_skipped` — it now explains why instead of lying.
10. Audio regression: mixer still controls volume during geometry play.

## v0.6.2 — Audio mixer integration (Pi 5 re-verification)

**Defect**: Studio Audio Lab mixer controls had no effect on audible
Runtime output. Root cause: the `character_media` → content-player
volume callback only ran when a standalone audio-file instance existed
on the media bus — video playback creates no such instance, so
`set_volume`/`set_mute` never reached the content player. The callback
also divided by 1e4, producing a 0–1 value into a 0–100 setter (~mute).

**Fix**: bus-level `_media_effective()`/`_push_media_volume()` — the
engine pushes `master × character_media × duck` (0–100, ceiling-capped)
to the content player whenever it changes (`_reapply` + `pump`
convergence), so mixer changes land immediately and media started
later inherits the live mixer state. Added bus solo (`soloed` flag,
`POST /audio/solo`, Studio S buttons) and `media_link` diagnostics in
`/audio/status` (effective % → pushed % → applied player %).

**Physical validation — perform on the Pi 5 (owner: Rick)**:

1. Deploy v0.6.2 (`git pull`, restart `magicmirror-runtime`), connect
   Studio to the live Runtime, open Audio Lab → Mixer.
2. Play a video with audible audio from Media Library, then while it
   plays:
   - Drag **Master** → volume changes within ~1 s. Master at **0%** =
     silence; restore.
   - Drag **Character Media** → only the video's audio changes.
   - **M** on Character Media → video silent; unmute restores.
   - **S** on Music (or any bus) → everything except that bus goes
     silent, including the video (solo gates `character_media`);
     un-solo restores.
3. Start a second clip → it inherits the current mixer level (no reset
   to a fixed volume).
4. Play a standalone audio asset on another bus (Sound Effects) → its
   fader controls it independently; video unaffected.
5. Diagnostics row under the mixer shows
   `media link eff X% → player Y%` — verify player % follows mixer
   within ~1 s of each change; `/api/v1/audio/status` → `media_link`
   shows `effective_pct`, `pushed_pct`, `player_pct`.
6. Regression: black underlay unchanged — no desktop flash during any
   audio adjustment; underlay is `--no-audio` (silent by construction).

## v0.6.1 — Display stabilization (Pi 5 re-verification)

**Defect**: the Raspberry Pi desktop briefly appeared when a clip ended
and the Runtime returned to black. Root cause: libvlc destroys its video
window on every `stop()`, and every transition (`clip→idle`, `clip→clip`,
`black→clip`, errors) stopped the player first — leaving a window-less
gap where the compositor showed the desktop. The 0.2 s end-of-media
timer widened that gap.

**Fix**: a persistent black underlay — a second libvlc player on its own
instance, looping the black frame fullscreen for the Runtime's entire
lifetime. It maps once at engine start, before any content window, so
every content vout maps/unmaps above it. Transition gaps now expose
black, never the desktop; the fullscreen underlay also keeps the
compositor's fullscreen layer occupied so the panel/taskbar cannot
resurface mid-transition. New display config key `persistent_underlay`
(default on, applies live via `POST /display/config`).

**Physical validation — perform on the Pi 5 (owner: Rick)**:

1. Deploy v0.6.1 to the Pi (`git pull`, restart `magicmirror-runtime`).
2. From Studio, play 50 consecutive clips against the live Runtime
   (Media Library → play each, or script `POST /api/v1/media/play` with
   alternating clips; mix short and long clips, include at least one
   image and one deliberate bad path):
   - **Idle→video**: no desktop frame visible at clip start.
   - **Video→idle**: at each clip end, screen goes black — no desktop,
     no taskbar, no wallpaper flash.
   - **Video→video**: between consecutive plays, only black.
   - **Error/interruption**: bad path and mid-clip `media/stop` return
     to black cleanly.
   - Pass = 0 visible desktop frames across all 50 cycles.
3. Check `journalctl -u magicmirror-runtime` for
   `black underlay surface active` at startup; no underlay warnings.
4. Maintenance still works: System → Maintenance shows the desktop;
   Resume restores black. `display.status` reports normally.
5. If ANY desktop frame appears: check
   `POST /display/config {"persistent_underlay": false}` then `true`
   re-establishes coverage, and capture `grim` screenshots at transition
   boundaries to isolate which edge still leaks.

## v0.2.1 — Stabilization (hardware defect re-verification)

The v0.2.0 field test found defects MM-001…MM-010. v0.2.1 fixes them in
code; each item below must be **re-verified on the physical Pi by the
project owner** — do not check these off based on automated tests:

| # | Defect | Fix | Re-verify on hardware |
|---|--------|-----|-----------------------|
| MM-001/002 | Return to Black exposed desktop (corrupt black PNG — `libpng: IDAT incorrect data check`) | PNG regenerated + validated at startup | Return to Black shows fullscreen black, no desktop; no libpng errors in `journalctl -u magicmirror-runtime` |
| MM-003/004 | Display reported 1024×600 landscape / x11; rendered ~338×600 | Wayland socket discovery + wlr-randr + effective-geometry xrandr parse | Studio display page shows 600×1024, portrait, session `wayland`, source `wlr-randr`, transform `270`; fit renders 576×1024 (12px side margins) |
| MM-005 | No way to refresh geometry after OS change | `POST /display/refresh` + Studio "Refresh Detection" button | Rotate display in OS → Refresh Detection → new geometry shown, no restart |
| MM-006/007 | Scaling/scale/offset controls had no effect | In-place config mutation + live `video_set_scale`/`aspect_ratio` + croppadd offsets | Fit/Fill/Stretch visibly change rendering; scale % resizes; offsets move content; Apply response lists `applied_now` |
| MM-008 | Test Display was a stub | Real calibration pattern on surface | Pattern appears fullscreen: border, crosshair, corners, safe area, arrow, "600x1024"; auto-returns to black after ~8s |
| MM-009 | Screenshot failed silently | grim via discovered Wayland env | Capture Screenshot returns an image or an explicit diagnostic message |
| MM-010 | Maintenance/Resume didn't change the display | vout surface destroyed/recreated | Maintenance exposes the desktop; Resume restores black + DORMANT; Studio shows `surface_released`/`black` |

Regression checks (keep green): playback, portrait scaling, black
surround, character centering, decorations hidden, WayVNC access.

## v0.2.0 — Sprint 2 (display / playback / maturity)

Physical commissioning checklist — **none of these are claimed verified**;
they require the real Pi + Studio pair:

- [ ] Runtime starts successfully after boot (graphical session ready)
- [ ] Studio connects to Runtime (`/api/v1/health`)
- [ ] Runtime displays a pure black fullscreen surface (no desktop)
- [ ] Persophany awakening animation plays
- [ ] Video scales correctly to the 600×1024 portrait display (fit)
- [ ] No window decorations visible
- [ ] No desktop or taskbar visible
- [ ] Mouse cursor is hidden
- [ ] Playback progress reported accurately in Studio (position/duration/%)
- [ ] Playback completion detected (status → `completed`)
- [ ] Awakening transitions automatically to Idle when configured
- [ ] Idle animation loops correctly
- [ ] Return to Black works correctly (no desktop flash)
- [ ] Maintenance Mode restores desktop access (VNC/local)
- [ ] Resume Mirror Operation restores the black surface + DORMANT
- [ ] Display calibration settings persist across restart
- [ ] Remote display preview works or reports its limitation accurately
- [ ] Audio playback validated (routing + volume)
- [ ] Runtime recovers to DORMANT after reboot
- [ ] Studio simulated device remains fully operational

Environment notes from the dev Pi 3 commissioning (Trixie): Wayland +
XWayland, VLC 3.0.24, DRM Video Accel hw decode, `DISPLAY=:0` via
XWayland, rotated 600×1024.

## v0.1.0 — Sprint 1

## Software acceptance (verified by automated tests + smoke test)

| # | Criterion | Status |
|---|---|---|
| 1 | Studio launches on dev PC | ✅ verified |
| 2 | Database initializes | ✅ verified |
| 3 | Persophany & ORION in Character Studio | ✅ seeded |
| 4 | Characters create/edit | ✅ tested |
| 5 | Media upload + preview | ✅ tested |
| 6 | Simulated mirror registration | ✅ seeded + tested |
| 7 | Real Pi runtime registration | ✅ implemented (form + validation) |
| 8 | Studio authenticates + retrieves health | ✅ tested (sim); hardware pending |
| 9 | Media transfer to runtime | ✅ tested (sim); hardware pending |
| 10 | Checksum verification | ✅ tested |
| 11 | Remote playback initiation | ✅ tested (sim); hardware pending |
| 12 | Remote stop | ✅ tested (sim); hardware pending |
| 13 | Black display return | ✅ tested (sim); hardware pending |
| 14 | Volume adjustment | ✅ tested (sim); hardware pending |
| 15 | Experiences create + execute | ✅ tested |
| 16 | Runtime state reflected in Studio | ✅ tested |
| 17 | Event logs visible | ✅ tested |
| 18 | Mobile browser access | ✅ implemented (/mobile) |
| 19 | Runtime operates without Studio | ✅ by design — standalone service |
| 20 | Automated tests pass | ✅ see test results |
| 21 | Install instructions complete | ✅ docs + scripts |

## Hardware validation — OUTSTANDING (not yet performed)

These require a physical Raspberry Pi and must be validated on-device:

- [ ] Fullscreen video playback performance on Pi 3 (codec/bitrate limits)
- [ ] Audio output routing and quality (HDMI vs 3.5mm vs USB)
- [ ] Portrait/landscape orientation on real display
- [ ] Black frame persistence between experiences (X11 vs Wayland)
- [ ] systemd autostart + recovery after power loss
- [ ] cvlc vs python-vlc backend comparison on hardware
- [ ] Thermal behaviour during extended playback
- [ ] Network resilience (WiFi drop → reconnect → command acceptance)

## Security notes

- Runtime API requires bearer token; Studio never exposes the token in
  list views or logs.
- The Studio UI/API is unauthenticated — acceptable only on a trusted LAN
  in v0.1. Add admin auth before any non-local deployment.
- Uploads: extension allow-list, size cap, sanitized names, atomic writes.
- Runtime exposes no shell/exec endpoint; ad-hoc play paths are confined
  to the media directory.
- Tokens/credentials live in `.env` / `config.yaml` — both gitignored.

## v0.7.0 — Guest Interaction Engine (Pi microphone commissioning)

**Status: physical commissioning PENDING — requires a USB microphone on
the Pi 5.** The engine ships with `interaction.provider: auto` — ALSA
`arecord` when available, otherwise the simulated provider (startup is
never blocked by a missing mic).

**Hardware setup**:

1. Plug a USB microphone (or USB sound card + mic) into the Pi.
2. `arecord -l` — note the card name (v0.7.2+ prefers the stable
   `plughw:CARD=<name>,DEV=<n>` form shown in the Lab device list;
   `hw:X,Y` still works but can shift across reboots).
3. In `config.yaml` set
   `interaction.device: "plughw:CARD=Device_1,DEV=0"` and
   `interaction.provider: arecord` (or leave `auto`); restart
   `magicmirror-runtime`.
4. Studio → **Interaction Lab** → pick the device → **Calibrate
   ambient** with the room quiet — sets `ambient_dbfs`; the speech
   threshold rides `sensitivity` above it.
5. Arm a session, speak normally, watch the level meter + state chips:
   `armed → listening → speech_active → end_of_speech_candidate →
   response_complete`. Tune `sensitivity`/`end_silence_ms` for the room.

### v0.7.2 — detection geometry (reference measurements)

Commissioned rig: ambient −41.5 dBFS · TV background −34 · speech −29.

- `sensitivity` maps to a **20→2 dB margin above ambient**
  (0%→20 dB, 60%→9.2 dB, 100%→2 dB). 60% gives a −32.3 dBFS
  threshold: speech detects, TV does not.
- **Margin (dB) override** in the Lab sets `margin_db` directly
  (0–30) for rooms the slider can't express; clear the field to return
  to sensitivity-derived margins. Apply shows the runtime's reported
  threshold (readback), not intent.
- The Lab chart plots a rolling 30 s level trace with ambient,
  threshold and peak reference lines plus speech-frame markers —
  verify quiet-room frames stay below the threshold line before
  arming.
- `capturing` in status is honest: open + live subprocess + frames
  within 3 s. `proc_alive`/`frame_age_s` expose the subprocess state.
6. Run Operation North Pole (seed rev 3): the listen scene's arm waits
   until Santa's question clip finishes (+ `suppress_ms` echo window);
   a spoken reply drives `interaction.response_complete` → the Tinsel
   call → Nice List reveal. Staying silent ~10 s drives
   `interaction.timeout` → the no-response path.

**Limitations**: no acoustic echo cancellation — speakers near the mic
can retrigger detection during playback tails (`suppress_ms` covers the
usual gap; increase it if needed). Overlapping guest speech and loud
ambient music raise the effective threshold — recalibrate per venue.
Raw audio is never stored.

**Diagnostics**: `kill -USR1 <pid>` stacks; System Health →
`interaction` card shows provider/device/capture state and reports
UNCOMMISSIONED until the first real capture; `interaction.device`
events log disconnect/reconnect.

## v0.8.0 — Voice Activation (Pi speech recognition commissioning)

**Status: physical commissioning PENDING — requires a USB microphone
and a provisioned Vosk model on the Pi 5.** Provision with
`deployment/raspberry-pi/install-vosk.sh` (installs the `vosk` wheel +
downloads `vosk-model-small-en-us-0.15` into `$MM_HOME/models` — the
only networked step; recognition is fully offline afterwards).

**Preflight**:

1. `runtime/venv/bin/python -m scripts.speech_diag --devices` — confirm
   the USB mic enumerates; set `interaction.device` to the stable
   `plughw:CARD=<name>,DEV=<n>` id if more than one device exists.
2. `runtime/venv/bin/python -m scripts.speech_diag --seconds 15` — all
   checks PASS: arecord, vosk package, model load, mic frames, at least
   one final transcript. Speak the configured incantation.
3. Studio → **Interaction Lab** → Voice Recognition section:
   provider `vosk`, model_state `ready`, mic feed `yes`.
4. Start monitoring (mode → `monitor`), speak — partials/finals stream
   into Live transcript. Test match dry-runs rules without launching.

**Controlled activation protocol — 20 attempts minimum.** Record
success, false activations and latency (speech→playback start) for
each attempt; establish a baseline BEFORE tuning thresholds.

| # | Attempt | Expected | Result |
|---|---------|----------|--------|
| 1–6 | Spoken incantation, primary phrase | activation | |
| 7–9 | Alternative phrase | activation | |
| 10–12 | Reasonable pronunciation variation | activation | |
| 13–15 | Second/third speaker voices | activation | |
| 16–17 | Unrelated conversation near the mic | no activation | |
| 18 | Background TV/dialogue playing | no activation | |
| 19 | Incantation while Santa is speaking | rejected (`inhibited`) | |
| 20 | Incantation during running experience | rejected (`inhibited`/busy) | |

**Acceptance checks** (all must pass):

- [ ] Mic audio reaches Vosk (`frames_in` growing in status)
- [ ] Spoken phrases appear in Studio (Live transcript + journal)
- [ ] Normal conversation does NOT activate
- [ ] Configured incantation activates Operation North Pole
- [ ] Pronunciation variants recognized (fuzzy threshold 0.8)
- [ ] Multiple speakers succeed
- [ ] Background TV does not trigger false activation
- [ ] Santa's own dialogue never reactivates (playback + settle_ms
      inhibition; check `inhibition_reason` in status while he speaks)
- [ ] Repeated incantations cannot overlap runs (cooldown →
      `rejected: cooldown`/`busy` in the journal)
- [ ] Recognition re-arms after Santa returns dormant
- [ ] Works with Studio disconnected (Runtime-owned activation)
- [ ] Works with internet disabled (offline ASR + Director)
- [ ] Video playback quality and seamless transitions unaffected
      (watch for dropped frames during recognition)
- [ ] Recognition recovers after `sudo systemctl restart
      magicmirror-runtime` (`.speech.json` restores config/rules/mode)

**Tuning**: raise `fuzzy_threshold` (per rule, up to 0.9) if the TV or
conversation falsely matches; lower toward 0.7 if legitimate
incantations miss. `confidence_min` adds a recognizer-confidence gate
where the model reports it. `settle_ms` lengthens the echo window if
Santa's tail audio is still matching. The journal
(`/api/v1/speech/journal`) captures every attempt with its rejection
reason — use it to classify failures before changing thresholds.

**Diagnostics**: System Health → `speech` card — provider/model state,
mic feed, queue depth, latency, counters, active inhibition reason;
UNCOMMISSIONED until the first real recognition. Without vosk or a
model the card reports OFFLINE/not_configured and every other
subsystem is unaffected.

## v0.9 — Operational Resilience & Appliance Mode

**Goal**: the mirror boots, recovers and protects the display with no
operator, no SSH session and no network. Studio remains a commissioning
tool — never an operational dependency.

**Setup**: `deployment/raspberry-pi/install.sh` installs both units;
then `sudo bash deployment/raspberry-pi/appliance.sh enable` switches
development → appliance mode.

**Acceptance checklist** (target: Runtime back ≤30s after termination):

- [ ] **Cold boot** — power on; Runtime reaches DORMANT with black
      surface, no login or SSH required
- [ ] **Power interruption** — appliance returns to dormant readiness
      after the boot cycle
- [ ] **SSH disconnect** — close the session mid-run; playback
      continues (verify `journalctl -u magicmirror-runtime` keeps
      appending)
- [ ] **Kill the Runtime** — `sudo kill -9 <pid>`; systemd restarts it
      within ~5s; `GET /api/v1/system/lifecycle` shows
      `last_exit.clean=false` and an incremented `boot_count`
- [ ] **Black guard while Runtime is dead** — with the runtime stopped,
      the screen stays black (no desktop flash);
      `sudo systemctl stop magicmirror-black` is the documented escape
- [ ] **Wi-Fi down 5 min** — pull the AP or block the client; local
      playback, Director, audio and voice activation all continue;
      `/api/v1/network/status` reports the outage with `lost_at` and
      `offline_duration_s` growing
- [ ] **Wi-Fi restored** — NetworkManager reconnects on its own
      (`autoconnect-retries 0`, powersave off); Studio reachable again;
      `restored_at` recorded
- [ ] **No internet** — WAN disabled; offline voice activation and
      local experiences keep working end-to-end
- [ ] **Studio closed** — kill Studio; Runtime runs independently
- [ ] **Wrong boot orientation** — boot in landscape; persisted
      portrait calibration applies before the first media cue (verify
      `display` readiness + geometry in `/api/v1/system/readiness`)
- [ ] **Display geometry change** — rotate via `wlr-randr`/`xrandr`
      while running; Display health provider detects drift and
      recovers without losing `.display.json` calibration
- [ ] **Crash loop** — force repeated failures; systemd
      `StartLimitBurst` gives up cleanly and `runtime_lifecycle`
      health reports it
- [ ] **ESP32 unplugged** — device component reports `degraded`/
      `skipped`, `ready` stays true, local experiences still run
- [ ] **Overnight idle** — next morning: heartbeat fresh in
      `system/lifecycle`, voice activation still fires
- [ ] **Operation North Pole regression** — full run: seamless
      transitions, ducking, listening branch and farewell path all
      identical to pre-v0.9 behavior
- [ ] **Back to development** — `appliance.sh dev` stops the black
      guard; normal commissioning workflow (desktop, Studio,
      manual `python -m runtime.main`) available again

**Where to look**: System Health → `runtime_lifecycle`, `network` and
`display` cards; `GET /api/v1/system/{readiness,lifecycle}` and
`/network/status`; `appliance.sh status` + `logs` for the same data
without Studio.

**Production reports** (Studio-only): Experience Designer →
**Reports…** → Storyboard / Script & Dialogue / Cue Sheet. Verify:
the flow diagram matches the intended choreography (loops don't
duplicate scenes), panels stay whole across page breaks in Print
Preview, deployed-only assets show a placeholder (not a fetch), and
scenes without recorded dialogue are marked "not recorded" — never
invented.

## v0.9 — Appliance Readiness & Autonomous Recovery

The appliance-release physical acceptance table. Every row must pass
on the commissioned Pi **in appliance mode** before the release ships.
Run `bash scripts/appliance_diag.sh` after failures — it captures the
full bundle (units, lifecycle, API, display, audio, mic, netwatch,
journals) into `$MM_HOME/diag-<ts>.txt`.

Target: operational readiness (dormant black, activation armed)
**within 60 seconds** of power-on, subject to hardware init.

| # | Test | Pass criteria |
|---|------|---------------|
| 1 | Normal reboot (`sudo reboot`) | Fully autonomous startup; dormant black; activation armed — no keyboard/SSH/Studio |
| 2 | Cold power-on | Same as reboot — OS autostart → black guard → runtime → dormant |
| 3 | Repeated cold starts | **10 consecutive** successful starts; `journalctl -u magicmirror-runtime -b` clean each time |
| 4 | Display persistence | Portrait 1920×1080 @ commissioned rotation after every boot; `display_commission.sh verify` exits 0; `commission.verified: true` in `/display/status` |
| 5 | Audio persistence | Commissioned USB speaker resolves (`plughw:CARD=…` in audio health `output_resolution`); audible character playback |
| 6 | Microphone persistence | `arecord -l` device present; interaction provider `connected`, `capturing` true; voice activation fires |
| 7 | Runtime termination | `sudo kill -9 <runtime pid>` → systemd restarts ≤ ~10s; black guard covers the gap; `lifecycle.last_exit.clean=false` |
| 8 | SSH disconnection | Runtime continues; no hangup death |
| 9 | Studio restart | Studio reconnects on return without runtime-side steps |
| 10 | Wi-Fi interruption | Watchdog recovers: `netwatch.json` shows `recovering` → `connected`, `recoveries` incremented, escalation tier recorded |
| 11 | Offline startup | Boot with AP down — local experience arms, dormant black, no degradation beyond `network OFFLINE` |
| 12 | USB mic reconnection | Unplug/replug mid-run — `disconnected` then `reconnected` events; capture resumes without restart |
| 13 | USB speaker reconnection | Unplug/replug mid-run — audio health `audio_output_missing` clears, playback routes to commissioned device |
| 14 | Experience restoration | ONP armed at boot (readiness `experiences: ok`, `n armed`); no auto-play — stays dormant until activated |
| 15 | Dormant display | Black surface only — no desktop, no cursor, no console text visible at any boot phase |
| 16 | Manual intervention | Zero during normal startup — the count of operator touches per boot is the metric |

**Commissioning commands (one-time, on the Pi):**

```bash
# compositor rotation — persists .display-os.json + labwc autostart
bash scripts/display_commission.sh persist --rotation 90   # or 270

# stable audio id — pick the USB speaker's plughw:CARD= id:
aplay -l          # then Studio → Audio Lab → output device

# stable mic id — pick the USB mic's plughw:CARD= id:
arecord -l        # then Studio → Interaction → device

# enable appliance supervision (runtime + black guard + netwatch)
sudo bash deployment/raspberry-pi/appliance.sh enable
```

**Regression:** the full ONP experience must behave identically to
pre-sprint behavior — seamless transitions, ducking, single volume
writer, listening branch, farewell path.

## v0.12 — Christmas Readiness & Experience Lifecycle

Deployment (Pi 5 — after the soak test completes; do NOT restart during
an active soak):

```bash
cd /path/to/magicmirror && git pull origin main
# restart runtime + studio services; no new dependencies
```

Migration notes:

- Studio DB gains `media_assets.revision_history` (additive ALTER,
  applied automatically at boot).
- `INTERACTION_CONTRACT_VERSION` 1.2.0 / `SPEECH_CONTRACT_VERSION`
  1.2.0 — older reports and package imports remain valid.
- `.speech.json` now carries `groups` (encounter history/cooldowns);
  an absent key loads empty — existing single-experience rules are
  unaffected.
- `POST /interaction/calibrate` now persists via the engine —
  calibration survives restart (the R0103 defect). Re-run calibration
  once after deploy to establish a persisted `ambient_dbfs`.

Physical acceptance gates (operator on the Pi — not markable from
automation):

| # | Test | Pass criteria |
|---|------|---------------|
| 1 | Calibration ritual package | `docs/examples/magical-awakening-calibration.json` experience: particles play, quiet prompt, `calibration_completed` → chime; `ambient_dbfs` + threshold visible in Interaction Lab and persist across runtime restart |
| 2 | Calibration noise rejection | TV/conversation during the window → `calibration_failed` (speech_or_noise_detected) → graceful retry/fallback scene; prior calibration retained |
| 3 | Calibration cancel | Scene exit mid-window → `calibration_cancelled`; voice activation mode restored; no wedge |
| 4 | Summoning sequence | Repeated "bring santa" summons deliver encounters in member order (Nice List → Workshop → …); no immediate repeat; completed-only consumption |
| 5 | Cooldown + theatrical | Inside group cooldown or at sequence exhaustion the unavailable experience plays once, guarded — a second summon inside `unavailable_cooldown_s` does not retrigger it |
| 6 | Overlap guard | A second summon while an encounter runs is rejected (`group_in_flight` in the report) — never two experiences |
| 7 | Operator reset | Studio Speech Lab reset clears history; next summon starts at member 0; survives runtime restart |
| 8 | Asset replace | Media Library → Replace on a referenced asset: same id, version+1, references intact; published experience unchanged until explicit transfer; rollback restores prior content |
| 9 | Delete protection | Deleting a referenced asset is refused with the dependent list; after dependents are retired, delete succeeds |
| 10 | Report integrity | Back-to-back executions: no foreign scene/cue/media rows in a run's structured fields (foreign events appear `context_foreign_exec`); `final_state` populated; clean runs have no `open_at_termination` scenes |
| 11 | AV-sync watch | Long-uptime runs: `final_state.clock.wall_minus_mono_ms`, mixer `write_gap_max_ms`, `arm_to_first_frame_ms`, `playing_to_vout_ms` recorded in reports — collect evidence before/after the suspected drift window |

Regression: ONP Nice List Check and Santa's Workshop behavior
unchanged — transitions, ducking, listening branches, farewell paths.

## v0.13 — Long-Uptime AV Synchronization Investigation (diagnostic build)

Deployment (Pi 5):

```bash
cd /path/to/magicmirror && git pull origin main
# restart runtime + studio services; additive-only, no migrations needed
```

This build adds observational instrumentation + controlled isolation
levers. It does **not** change playback timing: 250 ms `av_sync_ms`
compensation, seamless/loop/end-hold/abort/dormant behavior, and the
queue-cap regulator (shipped `0` = off) are all unchanged. The
`production-av-accepted` tag is untouched.

### Hypothesis under test

The process-lifetime `aplay` output stream is fed by an app-side 20 ms
monotonic write clock, not by the sink. If app pacing and the ALSA
hardware sample clock disagree, the difference accumulates as queued
PCM in the pipe+ALSA buffers — audio progressively later, zero
underruns/late-writes, cured by restart (restart drains the buffers).
`mixer.stats.pipe_queue_ms` / `alsa_delay_ms` in each run report are
the proving evidence.

### Soak checkpoints (same asset each time: Elves' Council greeting,
`e14ff180c0d847508e738fea70f9203b`, 10,034 ms)

| Runtime uptime | Evidence |
|---|---|
| Cold start | Video + report |
| 15 min | Report + lip-sync observation |
| 30 min | Report + observation |
| 1 h | Report + observation |
| 2 h | Report + observation |
| 4 h | Report + observation |
| 6 h | Report + observation |
| 8–12 h | Video + report |
| 24 h | Final soak + report |

Do NOT restart between checkpoints. Record lip-sync
(good/degraded/unknown, audio leading or trailing) as a report
observation each run. An extended-idle test (no playback between
checkpoints) and a repeated-playback test are separate passes.

On each checkpoint also capture live evidence:

```bash
curl -H "Authorization: Bearer $TOK" http://<mirror>:<port>/api/v1/audio/output
```

Expected signature if the hypothesis is right: `pipe_queue_ms` /
`pipe_queue_max_ms` and `alsa_delay_ms` grow across checkpoints on the
SAME `stream_id`, while `late_writes` stays 0.

### P1B isolation procedure (only while degradation is present)

Each step is a separate repro — a successful reset destroys the failed
state. Idle-only; never mid-playback. Record a report after every step.

1. **Control — replay as-is.** Same asset again. Degraded → backlog
   survives replays (consistent with queue accumulation).
2. **Audio-output reset** (`POST /api/v1/audio/output/reopen` or
   Studio `/audio/api/output/reopen`). Tears the aplay pipe+ALSA
   buffers down while the media player stays up. Replay. Sync
   restored → the backlog lives in the output stream, not the player.
3. **Queue-cap control** (`POST /api/v1/audio/queue_cap {"ms": 200}`).
   Regulator suppresses queued *silence only* beyond 200 ms — content
   always written. If sync stops degrading over a repeat soak window,
   the write-clock/hw-clock divergence is confirmed as the mechanism.
   Reset to `0` after the experiment (diagnostic, not shipped).
4. **Runtime restart** — the established control. Sync restored and
   `pipe_queue` baseline ~0 on the fresh stream.

If step 2 alone restores sync: root cause is confirmed in the output
stream → the defensible fix is periodic idle drain/reopen or a
sink-paced write loop (never a scheduled runtime restart). If it does
NOT: the next suspect is the player/clock domain — re-examine
`request_to_playing_ms`, `arm_offset_ms`, `attach_to_release_ms`
across fresh vs aged reports.

## v0.14 — Permanent Long-Uptime AV Synchronization Correction

Deployment (Pi 5):

```bash
cd /path/to/magicmirror && git pull origin main
# restart runtime + studio services; additive-only, no migrations
```

The bounded-queue regulator now ships **ON**:
`audio.sink_queue_cap_ms: 40` in config defaults. While the measured
aplay pipe queue exceeds the cap, the mixer withholds GENERATED idle
silence only (ticks with no contributing source) — authored frames,
including authored silence, are always written. Rollback: set
`audio.sink_queue_cap_ms: 0` in config.yaml, or live
`POST /api/v1/audio/queue_cap {"ms": 0}` / Studio
`/audio/api/queue_cap`.

Audio Lab gained **Reopen Audio Output** — the idle-only operator
recovery control (no SSH needed), with a stream-identity/uptime/queue
readout in the device status line.

### Soak checklist (extended idle is the critical repro)

Same asset throughout: Elves' Council greeting
`e14ff180c0d847508e738fea70f9203b`. Fresh-runtime baseline first.
Export a Run Report + record lip-sync (good/degraded, audio leading
or trailing) as a report observation at each checkpoint:

- [ ] Cold start
- [ ] 30 min
- [ ] 1 h
- [ ] 2 h
- [ ] 4 h
- [ ] 6 h
- [ ] 8–12 h
- [ ] 24 h
- [ ] Separate repeated-playback soak

Do NOT reopen the stream or restart the runtime during a successful
soak. Expected healthy signature: `pipe_queue_ms` rides ≤ ~60 ms,
`silence_skips` grows during idle windows, `alsa_delay_ms` ≈ 450 ms
nominal, `request_to_playing_ms` a small positive span, `stream_id`
stable and unique per stream.

If degradation returns: preserve state, capture report + video,
record `/audio/api/output` output, then try the Audio Lab reopen —
that isolates whether the backlog re-formed.

### Revalidation

- [ ] Five-run commissioned AV fixture (lip sync)
- [ ] Nice List Check · Santa's Workshop · Elves' Council
- [ ] Loop-to-response replacement
- [ ] Abort during playback and during replacement
- [ ] Return to dormant
- [ ] Voice interaction (detection suppression + restoration)

## Physical Acceptance — Long-Uptime AV Synchronization (December 16, 2026)

**Accepted build:** `fef6e25` (runtime commit `fef6e25d739a25617bb4a24f8883658afef7d607`)
**Accepted tag:** `production-av-uptime-accepted`
**Acceptance asset:** `SANTA-ELFS-GREETNG_AND_QUESTION-001-v1.0.mp4`
(`e14ff180c0d847508e738fea70f9203b`, 10,034 ms)
**Physical acceptance:** confirmed by Rick — all checkpoint lip-sync
observations positive, including the final test at **24 h 47 m** of
uninterrupted runtime.

### Confirmed defect

`Mixer._loop` produces PCM on an application monotonic 20 ms write
clock; the USB audio device consumes on its own hardware clock. The
sustained ~54 ppm rate difference accumulated queued PCM in the aplay
pipe+ALSA buffers during extended uptime — ~1,040 ms after ~5.4 h idle
(R0116), delaying all audio. `POST /audio/output/reopen` alone restored
sync (R0117), proving the backlog lived in the output stream. The
correction (`audio.sink_queue_cap_ms`, shipped 40 ms) withholds
GENERATED idle silence while the queue exceeds the watermark —
authored frames are always written.

### Acceptance evidence

| Report | Runtime uptime | Queue evidence | Lip sync |
|---|---|---|---|
| R0116 (pre-fix) | ~5 h 24 m | 1,040 ms at termination | significant lag |
| R0127 | ~1 h 18 m | see report | good |
| R0128 | 4 h 14 m | 25 ms exec max | good |
| R0129 | 16 h 21 m | 30 ms exec max | good |
| R0160 | **24 h 47 m** | 45 ms exec max, 0 ms at close | good |

R0160 detail: one output stream (PID 2070278, `stream_id` 1, zero
reopens of either kind), 234 idle silence skips — the regulator
actively holding the watermark — zero underruns/late-writes, 250 ms
compensation unchanged. Defect closed for normal intermittent
playback.

### Continued monitoring

Each Run Report still carries `pipe_queue_ms`/`pipe_queue_max_ms`,
`queue_max_ms_exec`, `alsa_delay_ms`, `silence_skips`, stream
identity, `request_to_playing_ms`, and `reopens`/`manual_reopens`.
Healthy steady state: queue ≤ ~60 ms (cap + one frame), silence
skips accumulating during idle windows, ALSA delay ≈ 450 ms. If a
report ever shows sustained growth past ~100 ms, capture the report
and use Audio Lab → **Reopen Audio Output** — do not restart.

### Rollback

`audio.sink_queue_cap_ms: 0` in `runtime/config.yaml`, or live
`POST /api/v1/audio/queue_cap {"ms": 0}` — restores pre-correction
behavior (unbounded queue).

### Remaining limitations

- **Continuous playback is not covered by the regulator** — authored
  frames are never suppressed, so a multi-hour uninterrupted
  media/music experience could still accumulate queue at ~54 ppm.
  Not validated, not claimed. Idle windows drain any such residue.
- `pipe_queue_ms`/`alsa_delay_ms` are Linux-only readbacks.
- Accepted Pi reports show `git_dirty: true` — Pi-local untracked or
  modified state unverifiable from the repo. `runtime/config.yaml` is
  gitignored (device-local), so config cannot explain it; the tag
  marks the committed build `fef6e25`, which is the verified source.
- `arm_offset_ms` (~180 ms aged vs ~310 ms fresh) was investigated
  and determined not to be the physical sync error — left as
  diagnostic telemetry, not corrected.
