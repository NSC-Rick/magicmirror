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

## Restore procedures

- **Whole-tree revert to any baseline:** `git checkout <ref>` on the Pi
  repo, `pip install -r runtime/requirements.txt`, `systemctl restart
  magicmirror-runtime`. `.audio.json`/`.display*.json`/`config.yaml`
  are additive-only — no destructive migration either direction.
- **Partial revert of the integration:** `git revert 66129bc^..ebbfab2`
  as a series (each commit is independently reviewable), or revert
  individually — `5d80629` onward form the audio/video chain.
- **Config rollback without code revert:** none by design — the
  retired vlc/dmix backend is not a selectable option. Rollback is a
  code revert; `backend: simulated` remains for bench/dev only and
  always reports degraded readiness.
- **PoC re-verification after any restore:** `scripts/poc/` selftests
  run anywhere (`--selftest`); physical runs need the Pi + speaker.
- **Failed release candidate → last known-good:** `git checkout
  v0.9.0-rc.10` restores the pre-integration tree (with its known
  silent-audio defect); there is no accepted production release tag
  yet — the first one is cut after Gate E.

## Outstanding physical commissioning (gates to release)

B — playback battery on integrated runtime (PoC metrics + slow-mo
seam); C — 5 consecutive ONP orchestration runs; D — 10 cold boots;
E — bounded fault injection. See the mission's commissioning plan;
each gate's results append a row above before the release tag is cut.
