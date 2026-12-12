# Acceptance Record & Baseline Taxonomy

Formal record of what was physically accepted, under which parameters,
and how to restore each baseline. Terminology is deliberate: a PoC tag
is a **working prototype reference**, never an accepted production
Runtime.

## Baseline taxonomy

| Baseline | Reference | Meaning | Restore |
|---|---|---|---|
| **Accepted standalone PoC — B2** | tag `poc-b2-accepted` → `af17ac9` | Physically commissioned proof: predecoded ffmpeg→s16le audio + video-only VLC (`--no-audio`), single aplay owner. 11 clean cycles, 250 ms compensation, 100% PCM delivery, 0 underruns. | `git checkout poc-b2-accepted`; run `scripts/poc/av_pre_poc.py` + `poc_70/71` wrappers on the Pi. PoCs are self-contained — no production deps. |
| **Accepted standalone PoC — C** | tag `poc-c-accepted` → `80cee2e` | Physically commissioned proof: MediaListPlayer single-vout advance + TransSeq early-arm. 5/5 transitions: 4,970/4,970 dialogue frames, one ALSA connection, 0 underruns, 0 limiter, slow-mo confirmed no black flash. | `git checkout poc-c-accepted`; run `scripts/poc/av_trans_poc.py`, `poc_60/70/71/72`. |
| **Pre-integration production** | tag `v0.9.0-rc.10` → `ab9dccb` | Last production tree before the PoC port. Ships the retired concurrent-libVLC/dmix audio path — **silent on commissioned hardware** (defect #005 class). Restored ONLY for forensic comparison, not for deployment. | `git checkout v0.9.0-rc.10`; requires python-vlc + dmix-capable ALSA config (`audio.output_share/output_rate` keys are live there). |
| **Integrated production release candidate** | `main` after `66129bc…ebbfab2` (the PoC-port series) | Production port of A/B2/C. Passed automated Gate A (~815 tests green); physical Gates B–E **pending**. | `git checkout main` (or the merge SHA recorded at deploy time). |
| **Accepted production AV pipeline** | tag `production-av-accepted` → `d5e632e` | First physically accepted production media/audio lifecycle. 5 consecutive two-scene runs on the commissioned Pi 5 — both clips play, zero visible black flash between scenes. Carries the observable-state lifecycle architecture (advisory native notifications, verified verdicts, PoC-C reconcile poll). | `git checkout production-av-accepted`; `pip install -r runtime/requirements.txt`; `systemctl restart magicmirror-runtime`. |
| **Physically accepted production release** | *unassigned* | Assigned only after Gates B–E pass on the commissioned Pi and are recorded below. | The release tag once cut. |

## Physical acceptance record (PoC phase)

| Field | Value |
|---|---|
| Hardware | Raspberry Pi (see `appliance_diag.sh` capture), USB speaker at stable spec `plughw:CARD=Device,DEV=0`-class card-name id |
| OS deps | libvlc (apt), ffmpeg/ffprobe, alsa-utils (`aplay`, `arecord`) |
| PoC commits | `80cee2e` (C HEAD on main), `af17ac9` (B2 baseline) |
| Commissioning params | 48 kHz s16 stereo, 20 ms frames, `av_sync_ms = 250` (video leads audio), transition early-arm lead = 250 ms, single `aplay` output owner, `--no-audio` content players |
| Acceptance metrics | `output_opens == 1`; 0 source/sink underruns; 0 late writes; 0 limiter events; `pcm_holders == {aplay}`; dialogue frames 100%; `B_arm` before A's video end at queued boundaries; no orphans at termination |
| Evidence caveat | The 0 ms reported seam is a metric, not proof of visual continuity — the slow-motion recording is the physical evidence. |

## Integrated-candidate record

| Field | Value |
|---|---|
| Integration commits | `66129bc` commissioning repair → `5d80629` mixer → `b3c161d` backend swap/dmix retire → `da61f0f` video-only + AvLink → `50f93a8` MLP + TransSeq → `1a56344` config/persistence → `ebbfab2` bounded shutdown |
| New runtime dep | `numpy==2.2.6` (mandatory — 20 ms mix path; python-vlc 3.0.20123 optional/recommended on Pi) |
| New config | `audio.av_sync_ms` (Pi seeds 250), `media.transition_lead_ms` (None → inherits av_sync_ms), `display.seamless_transitions` (default true) |
| Retired config | `audio.output_share`, `audio.output_rate` (warn-and-ignore), `audio.backend: vlc` (no longer exists) |
| Persisted state | `.audio.json` now carries `av_sync_ms` alongside master/buses/ducking; `POST /api/v1/audio/av_sync` recalibrates live |
| Fixture assets | `scripts/poc/gen_fixtures.sh` → `$MM_HOME/commissioning/` (WAVs + lavfi clips; persistent, not /tmp) |

## Physical acceptance record — production AV (`production-av-accepted`)

| Field | Value |
|---|---|
| Commit | `d5e632e` on `main` (observable-state lifecycle ownership) |
| Hardware | Raspberry Pi 5, commissioned USB speaker + USB microphone |
| Result | **5/5 consecutive runs** of the two-scene experience — both clips play to completion; **zero visible black flash** between scenes |
| Journal signature per seam | `holding final frame` → `clip ended — final frame held` → `av attach`/`av arm` → `end-hold released — advancing over held final frame` → `first frame mapped Nms into play`; residue notifications logged as `unverified … dropped (mp=… mlp=… idx=…)` |
| Defect class retired | Outgoing-item event contamination of the incoming generation — supersessions emit a variable *multiplicity* of terminal notifications (`{Ended}`, `{Stopped}`, `{Ended+Stopped}` depending on the path). Two counted-ledger fixes (`a2aed94`, `6b43560`) each retired one surface; the observable-state verify (`d5e632e`) retires the class — a stale notification must now pass generation-ownership (`_exec_serial`), media-identity (`get_media().get_mrl()`), and sequence-state (`mlp.get_state()`) proofs simultaneously |
| Architecture | `_evt` ingest-only (no mutations on libvlc threads) → `_drain_events` serial gate → `_verify` on the executor (sole native-call owner) → `_apply` sole mutation point → `_reconcile` bounded poll recovers missing notifications |
| Known residual edges | Verdict latency = one executor hop (~ms); missing-notification recovery bounded by the 0.4 s drain tick; mid-queued-advance `mlp=Stopped` would need a new libvlc behavior not yet observed |

## Commissioned configuration (production-av-accepted)

| Subsystem | Commissioned state |
|---|---|
| Audio output | **Unified ALSA mixer** — `MixerAudioBackend`, single `aplay` owner, 48 kHz s16 stereo, 20 ms frames; USB speaker addressed by stable `plughw:CARD=…` id (device-name, not index) |
| AV sync | `audio.av_sync_ms = 250` — video leads audio by 250 ms; TransSeq early-arm lead inherits it |
| Transitions | `display.seamless_transitions: true` — MediaListPlayer single-vout advance + lifecycle-owned final-frame retention; `end_black=False` for experience-owned clips |
| Microphone | USB microphone, stable `plughw:CARD=…` id; `interaction.provider: arecord` |
| Storage | External **1 TB ext4** volume carries `MM_MEDIA_DIR` — mounted by **UUID** in `/etc/fstab` (no `/dev/sdX` names); the runtime unit carries **storage protection** (`RequiresMountsFor=`/mount dependency) so the service can never start into an unmounted shadow directory and write the SD |
| Persisted state | `$MM_HOME/media/.audio.json` (av_sync + volumes), `.display*.json`, `.interaction.json`, `.speech.json`, `.experiences.json`, `netwatch.json` |

## Restore & rollback procedures

- **Last known-good (production AV):** `git checkout
  production-av-accepted` on the Pi repo, `pip install -r
  runtime/requirements.txt`, `systemctl restart magicmirror-runtime`.
  This is the default rollback target for any post-`d5e632e` defect.
- **Whole-tree revert to any baseline:** same procedure with `<ref>`
  = `poc-b2-accepted` / `poc-c-accepted` / `v0.9.0-rc.10` (forensic
  only — carries the silent-audio defect). `.audio.json`/
  `.display*.json`/`config.yaml` are additive-only — no destructive
  migration either direction.
- **Partial revert of a fix series:** `git revert <sha>` per commit —
  the lifecycle series `a2aed94 → 176ea5b → 6b43560 → d5e632e` is
  individually reviewable; reverting `d5e632e` alone re-exposes the
  superseded-terminal contamination class and is NOT a supported
  production state (kept for bisection only).
- **Config rollback without code revert:** none by design — the
  retired vlc/dmix backend is not a selectable option. Rollback is a
  code revert; `backend: simulated` remains for bench/dev only and
  always reports degraded readiness.
- **Storage failure recovery:** if the 1 TB volume is absent, the
  unit's `RequiresMountsFor=` guard keeps `magicmirror-runtime`
  stopped — restore the mount (`mount -a`, verify `findmnt
  $MM_MEDIA_DIR`) then `systemctl start magicmirror-runtime`. Never
  populate the unmounted shadow directory.
- **PoC re-verification after any restore:** `scripts/poc/` selftests
  run anywhere (`--selftest`); physical runs need the Pi + speaker.
- **State preservation across rollback:** all commissioned state lives
  in `$MM_HOME/media/` on the external volume — a `git checkout`
  never touches it; a full reinstall copies `*.json` under
  `$MM_HOME/backups/install-<ts>/` first (installer does this
  automatically).

## Remaining acceptance gates (checklist to release)

Each gate's result appends a row to the production record above
before the release tag is cut.

- [ ] **Cold boot recovery** — 10 consecutive cold boots: runtime
  starts into the commissioned experience, black guard active, storage
  mount honored (no SD writes), mixer/speaker/mic re-enumerate, no
  first-run black flash.
- [ ] **Full Operation North Pole experience** — the complete scene
  graph end-to-end (not the two-scene subset): every transition seam
  clean, cues complete, no premature scene termination.
- [ ] **Interactive speech response & timeout handling** — USB mic
  activation → response path; timeout/inhibition behavior per the
  v0.7.2 checklist (`commissioning.md`); interaction survives scene
  transitions.
- [ ] **Extended runtime stability & resource-leak monitoring** —
  multi-hour soak: memory/FD/thread growth, mixer underruns, executor
  queue depth, media-recovery counters at rest.
- [ ] **Controlled fault recovery** — bounded injection (USB speaker
  unplug/replug, media file corruption, executor wedge → FATAL
  containment, storage detach): each fault contained, journal records
  the recovery path, no manual intervention needed.

## Post-stabilization roadmap

- **Experience Run Report** — per-run timeline artifact: scenes,
  cues, events, durations, transitions, failures, completion status.
  Feeds the remaining gates' evidence (cold boots, ONP runs, soak
  deltas) and the acceptance record rows. Not yet scheduled — the
  commissioning gates above take precedence.
