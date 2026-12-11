# Playback Architecture PoC — defect #005 engineering escalation

**Purpose**: evaluate playback architectures OUTSIDE the production
Runtime, on the real Pi 5 + USB speaker (CARD=Device_1), before any
rc.11. Each script is standalone, bounded, low-volume, finite-duration,
and prints a `RESULT:` line for the evidence matrix below.

## Wrapper environment hardening (post-acceptance repair)

The wrappers source `poc_env.sh`, which provides two fixes for the
commissioning failures seen in the field:

- `detect_session_env` — the same Wayland/X11 discovery as
  `display_commission.sh`/`audio_isolation_test.sh`. Under
  `sudo -u rick`, `XDG_RUNTIME_DIR` was stripped → libVLC reported
  "Invalid XDG_RUNTIME_DIR" or silently failed to map a vout → wrapper
  timeouts. All four runners now self-repair the session env.
- `tty_guard` — snapshots `stty -g` at entry, restores on EVERY exit
  path, and verifies no child corrupted terminal settings. Combined
  with `stdin=DEVNULL`/`-nostdin` on every ffmpeg/ffprobe/cvlc spawn
  and `</dev/null` on the harness invocations, this eliminates the
  post-test "dead echo / mangled paste" state that previously needed
  `stty sane`.

## Persistent fixtures (reboot-safe)

Media fixtures now resolve in order: explicit `MM_*` env →
`$MM_HOME/commissioning/<name>` (persistent) → legacy `/tmp/<name>` →
media-dir defaults. Generate the synthesized set once:

```bash
bash scripts/poc/gen_fixtures.sh        # writes $MM_HOME/commissioning/
```

`mm-santa-a/b.mp4` carry embedded audio tracks — required by B2/C's
predecode path. `/tmp` defaults are gone: tmpfs does not survive
reboots.

## The regression under evaluation

| Era | Path | Mixing |
|---|---|---|
| pre-v0.9 (v0.7.5) | `vlc.Instance()` no args → libvlc auto-aout → **pipewire/pulse server** | server-side, per-stream resample+mix |
| v0.9 rc.4–rc.10 | `--aout=alsa --alsa-audio-device=<plughw→dmix>` | direct-ALSA: exclusive → dmix single-rate shm |

Defect #005's original symptom (video audio → HDMI default sink while
the mixer pinned USB) was a **sink-selection** defect on a working
architecture. The fix chain bypassed the audio server entirely and
inherited every problem a server exists to solve: exclusive access,
format/rate negotiation, clock drift, session persistence.

## Scripts (run in order; stop the runtime first)

```bash
sudo systemctl stop magicmirror-runtime
export MEDIA=~/magicmirror-data/media
```

| Script | Proves | Look for |
|---|---|---|
| `poc_00_env.sh` | Is a pipewire/pulse server reachable from the service user? | `SERVER: pipewire-pulse OK` + sink names |
| `poc_10_dmix_baseline.sh` | CONTROL — reproduces the rc.10 failure | s2 (44.1k MP3) silent or `RESULT: FAIL` |
| `poc_20_default_aout.sh` | libVLC auto-aout (no pin) — video + VLC SFX + paplay all audible? | 3 RESULT lines PASS |
| `poc_30_pulse_pinned.sh` | `--aout=pulse` + explicit sink pin — deterministic routing | sink pinned, both audible |
| `poc_40_mixed_backend.sh` | libVLC video + NON-VLC SFX (paplay/pw-play/ffplay) | mixed backend passes |
| `poc_50_endurance.sh` | N cycles of the exact repro: video+SFX → video | all cycles PASS |

```bash
sudo systemctl start magicmirror-runtime
```

## Evidence matrix (fill during the run)

| Architecture | Dialogue audible | SFX concurrent | Sequential clean | Repeatable | Hot-plug | Complexity |
|---|---|---|---|---|---|---|
| A. dmix pinned (current) | | | | | | |
| B. libVLC auto→pipewire/pulse | | | | | | |
| C. libVLC `--aout=pulse` + sink pin | | | | | | |
| D. mixed: VLC video + alt SFX lib | | | | | | |
| E. unified in-app mixer | (deferred — high complexity) | | | | | |

## Environmental caveat to test FIRST

The runtime unit already sets `XDG_RUNTIME_DIR=/run/user/1000` and
`PULSE_RUNTIME_PATH=/run/user/1000/pulse` — verify uid 1000 is `rick`
(`id -u rick`) and the socket actually exists after `poc_00_env.sh`.
If the server exists but isn't reachable from the service context, the
rc.4→rc.10 direct-ALSA detour may have been chasing a missing env var.

## PoC A — unified real-time mixer (`poc_60_unified_mix.sh`)

Physical commissioning settled the architecture question: EVERY
multi-client route fails on this hardware (dmix, pulse aout, even two
concurrent native pw-play streams — all silent) while EVERY
single-stream route is audible (plughw, front:3, pw-play, premixed
files). `mixer_poc.py` therefore moves the mixing in-process:

- ONE process owns ONE physical PCM stream (`aplay` for `alsa`,
  `pw-cat`/`pacat` for `pipewire` — both proven single-stream audible).
- Independent sources decode to s16le/48k/stereo (`wave` for
  normalized wavs, `ffmpeg` pipe for mp3/mp4) → per-source gain,
  auto-duck on dialogue buses, manual `duck()`, fade in/out,
  peak-limiter clipping protection.

### Python 3.13 note + PoC-only dependencies

The Pi venv runs Python 3.13 — stdlib `audioop` is REMOVED (PEP 594).
`mixer_poc.py` picks the best available mix engine:

| Engine | Install (PoC scope only — NOT production) |
|---|---|
| `numpy` (preferred: int32 accumulators, exact clip) | `runtime/venv/bin/pip install numpy` |
| `audioop` (3.13 shim) | `runtime/venv/bin/pip install audioop-lts` |
| pure-python fallback | none — works but ~10× slower per frame |

Preflight reports missing deps with actionable messages; nothing is
required for a first run. numpy is a PoC-scoped dependency — installing
it into the runtime venv does NOT change production code paths (the
Runtime never imports it); a dedicated venv is equally fine.
- Instrumented: `output_opens` (must stay 1 across all cycles),
  sink underruns (aplay stderr xrun), source underruns, late writes,
  limiter events, errors, per-source lifecycle timestamps.

Acceptance scenario per cycle (~9s): Santa dialogue → bells cue at
+1.2s → independent bells gain changes → audible duck step → bells
faded out while dialogue continues → second clip enqueued with NO
output reopen. Repeated 5× per backend — deterministic PASS requires
opens==1, ≤2 underruns, zero errors.

```bash
sudo systemctl stop magicmirror-runtime
# Conservative first run: 1 cycle, 25% master, external timeout guard:
sudo -u rick bash scripts/poc/poc_60_unified_mix.sh both
# Full acceptance (5 cycles, louder):
sudo -u rick env MM_CYCLES=5 MM_MASTER=0.6 \
  bash scripts/poc/poc_60_unified_mix.sh both
sudo systemctl start magicmirror-runtime
```

The wrapper enforces `timeout -s TERM -k 10 $MM_MAX_S` (default 120s)
around every backend run; the mixer additionally self-terminates at
`--max-s` and kills all decoder/output children on shutdown.

**Interpreter selection**: `MM_POC_PY=/path/to/python` overrides;
else `./.venv-poc/bin/python` is used when present (the isolated PoC
venv holding numpy); else the runtime venv. The runtime is never
modified. The wrapper runs `mixer_poc.py --selftest` first — a
deterministic fake-sink regression (3 synthetic WAVs, complete
START→END lifecycles, bounded exit) — and aborts if it fails.

## PoC B — synchronized audiovisual playback (`poc_70_av_sync.sh`)

Direct ALSA won the output-backend bake-off (pw-cat broke its pipe
immediately; alsa passed 5×). `av_poc.py` keeps libVLC for VIDEO only
— `audio_set_callbacks` (the amem module) delivers decoded PCM into
the mixer as a `character_media` source. **No `--aout` flag exists, so
the player cannot open a device** — asserted by a `/proc/*/fd` scan
(only the aplay child may hold `/dev/snd/pcm*`).

Clock/latency model: libVLC paces `play_cb` at presentation time;
mixer-side latency is bounded by (a) a ~100 ms source queue that
**flushes-to-newest on overflow** (never blocks VLC's thread — the
deadlock vector), and (b) `aplay --buffer-time` capping the ALSA ring
(`MM_APLAY_BUFFER_US`, default 150 ms). `MM_AV_DELAY_US` optionally
feeds `mp.audio_set_delay`. Instrumented, not assumed: per-second
`media_time vs delivered_audio Δ`, pts arrival lag min/max, queue
depth, overflows, pcm-holder list.

```bash
sudo systemctl stop magicmirror-runtime
sudo -u rick bash scripts/poc/poc_70_av_sync.sh        # 1 cycle @ 40%
sudo -u rick env MM_CYCLES=5 MM_MASTER=0.6 \
  bash scripts/poc/poc_70_av_sync.sh                 # acceptance
sudo systemctl start magicmirror-runtime
```

## PoC B2 — predecoded audio (preferred; `poc_71_av_predecode.sh`)

Physical results killed approach A: VLC amem delivers PCM at decode
speed — 29.4% of dialogue was lost to queue saturation and ±980 ms
resyncs. **B2 removes the callback path entirely**: libVLC plays
video-only (`--no-audio` — no aout, no callback thread, no deadlock
surface) while ffmpeg predecodes the embedded audio through the
VALIDATED PoC-A `Source` mechanism — same decoder thread, prebuffer,
pacing, lifecycle.

- `PredecodedSource` = `Source` + `armed` gate: `take()` yields
  silence until the player reports `State.Playing` — measured
  `arm offset` is the co-start error (constant, not drift).
- `ffprobe` reads the audio stream `start_time`; nonzero offsets get
  silence frames prepended — original media timing preserved.
- Sync truth: per-second `media_time` vs `audio_delivered` Δ (should
  be a stable constant, not growing) + pcm-holder scan.
- Gates: `preflight → mixer selftest → preselftest (arm/offset/EOF)
  → smoketest (real ffmpeg+vlc init) → AV run`.

```bash
sudo -u rick bash scripts/poc/poc_71_av_predecode.sh   # 1 cycle @ 40%
sudo -u rick env MM_CYCLES=5 MM_MASTER=0.6 \
  bash scripts/poc/poc_71_av_predecode.sh            # endurance
```

`av_poc.py` is preserved for comparison — if B2 passes, the
callback adapter is retired.

**Defects fixed after the first physical run**:
- `run()` now exits when the scenario completes (`mx.finish()` →
  ~200 ms drain tail → close) — the previous "external timeout" was
  the mixer writing silence forever, not a device wedge.
- Scenario timing is driven by `wait_end()` on ACTUAL source
  completion — the fixed ~10 s mark/clear was killing src#3 mid-play
  (its END could never log). Sources now complete fully per cycle.
- Tail-drain "empty" takes were mislabeled underruns — a real `eof`
  flag now separates EOF from genuine decoder starvation.
- Bells audibility: sfx vol 0.65→0.90, DUCK_PCT 70%→55%, plus a
  per-source contribution table (frames/nz/underruns/peak_in/
  peak_out/RMS) proving each cue's presence in the mix.
- **ffmpeg stderr-pipe deadlock**: `stderr=PIPE` undrained → ~64 KB
  pipe buffer fills → ffmpeg blocks on write → decoder stalls forever
  (source stuck `playing`, underruns accumulating). stderr is now
  drained on a daemon thread keeping an 8 KB tail for errors.
- **AV compensation**: `MM_AV_SYNC_MS` (25 ms calibration steps) —
  positive pauses video after `Playing` so already-flowing audio
  catches up; negative arms audio early. Physically calibrated to
  **250 ms** on the Pi (natural lip sync).
- **Independent gains**: `MM_VIDEO_VOL` / `MM_SFX_VOL`.
- Stats dedupe: finished sources live in BOTH `mx.sources` and
  `mx.history` — contribution tables now dedupe by source id, and
  `expected`/`offset` are annotated on the row.
- VLC ended-state `get_time()==-1` is no longer reported as a sync
  measurement.

**B2 physically accepted** — tag `poc-b2-accepted` (commit af17ac9):
11 clean cycles, 100% dialogue PCM delivery, 0 underruns, single
persistent ALSA output, 250 ms compensation natural on the test asset.

Prefers `/tmp/mm-audio-test.wav` + `/tmp/mm-bells-test.wav` (reduced
amplitude) when present; override with `MM_VIDEO`/`MM_SFX`.

## PoC C — seamless AV transitions (`poc_72_transitions.sh`)

Two character clips back-to-back through ONE libVLC
`MediaListPlayer` — the list player advances items inside the same
vout, so the decoder/window chain survives the seam (no black flash,
no desktop exposure). `--no-audio` persists; both clips' audio are
`PredecodedSource`s on the `character_media` bus.

**Transition sequencing** — the core problem: B's dialogue must be
in-flight before B's video appears or the ~250 ms pipeline latency
puts video ahead. Pausing B's first frame (the B2 clip-start trick)
would freeze at the seam. `TransSeq` instead **early-arms** B:

    arm B at  max( A_dialogue_finished,  T_A_end − lead_ms )

- A's `finished` state guarantees zero dialogue overlap.
- `T_A_end − lead_ms` (lead = `MM_LEAD_MS`, default `MM_AV_SYNC_MS`)
  pre-positions B's PCM one pipeline-latency ahead of the cut.
- Fallback: if B's video appears while A's audio still trails, B's
  first frame is held (`pause`) until A finishes — bounded, logged.
- Clip A keeps the standard B2 co-start (arm at `Playing` + hold).

Ambience runs on the `ambience` bus as a looped source across the
entire sequence (auto-ducked under dialogue); continuity is measured
as frames delivered across the seam. SFX cue fires mid-A.

Diagnostics per cycle: `armA_off`, `seam` (item-change → first valid
B position), `B_arm_vs_video` (arm vs first B frame), early/hold
path taken, per-source `frames/expected`, ambience seam-frame count.

```bash
sudo -u rick bash scripts/poc/poc_72_transitions.sh   # 1 A->B cycle
sudo -u rick env MM_CYCLES=5 MM_MASTER=0.6 \
  bash scripts/poc/poc_72_transitions.sh              # acceptance
```

Env: `MM_VIDEO_A` `MM_VIDEO_B` `MM_AMBIENCE` `MM_SFX` `MM_AV_SYNC_MS`
`MM_LEAD_MS` `MM_VA_VOL` `MM_VB_VOL` `MM_AMB_VOL` `MM_SFX_VOL`
`MM_CYCLES` `MM_MASTER` `MM_MAX_S` `MM_POC_PY`.

Known limits: `seam_ms` measures libVLC's item-change→first-position
latency (vout reuse assumed; if a vout rebuild flashes black on this
backend the number will show it as a spike); the video-hold fallback
freezes B's first frame — its duration is logged, not hidden.
