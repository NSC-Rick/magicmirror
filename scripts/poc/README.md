# Playback Architecture PoC — defect #005 engineering escalation

**Purpose**: evaluate playback architectures OUTSIDE the production
Runtime, on the real Pi 5 + USB speaker (CARD=Device_1), before any
rc.11. Each script is standalone, bounded, low-volume, finite-duration,
and prints a `RESULT:` line for the evidence matrix below.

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
